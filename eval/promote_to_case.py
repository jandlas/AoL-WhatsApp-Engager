"""Promote a real production conversation into a permanent eval case.

Usage::

    python eval/promote_to_case.py --phone +91... [--case-id case_NN] [--lang english]

Reads the conversation history for ``phone`` from ``conversation_state.json``,
extracts the lead's replies (we drop the coordinator turns — the eval simulates
those), and appends a new case to ``eval/data/conversation_cases.json``.

This is the "system learns from production" loop: every new failure mode found
in production can be promoted into a permanent regression test in seconds.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Make project root importable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rich.console import Console

from modules import conversation

console = Console()

CASES_PATH = Path("eval/data/conversation_cases.json")


def _next_case_id(existing: list[dict]) -> str:
    nums: list[int] = []
    for c in existing:
        cid = c.get("id", "")
        if cid.startswith("case_"):
            head = cid.split("_", 2)[1] if "_" in cid[5:] else cid[5:]
            try:
                nums.append(int(head))
            except ValueError:
                continue
    next_n = (max(nums) + 1) if nums else 1
    return f"case_{next_n:02d}_promoted"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python eval/promote_to_case.py",
        description="Promote a production conversation into a permanent eval case.",
    )
    parser.add_argument("--phone", required=True, help="Lead phone (E.164).")
    parser.add_argument("--case-id", help="Override the generated case ID.")
    parser.add_argument(
        "--lang",
        default="english",
        choices=["english", "hindi", "hinglish"],
        help="Language tag for the case. Default: english.",
    )
    parser.add_argument(
        "--max-turns",
        type=int,
        default=5,
        help="max_turns for the new case. Default: 5.",
    )
    parser.add_argument(
        "--note",
        default="",
        help="Optional note describing what this case is testing.",
    )
    args = parser.parse_args(argv)

    state = conversation.load_state()
    cs = state.get(args.phone)
    if cs is None:
        console.print(f"[red]No conversation for phone {args.phone!r}.[/red]")
        return 1

    lead_replies = [
        h["text"] for h in cs.history if h.get("role") == "lead" and h.get("text")
    ]
    if not lead_replies:
        console.print(
            f"[yellow]Conversation has no lead replies yet — nothing useful to "
            "promote.[/yellow]"
        )
        return 1

    # Load existing cases.
    if CASES_PATH.exists():
        with CASES_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {"cases": []}
    existing = data.get("cases") or []

    case_id = args.case_id or _next_case_id(existing)
    new_case = {
        "id": case_id,
        "language_tag": args.lang,
        "lead": {
            "lead_name": cs.lead_name,
            "program_interest": cs.program_interest,
            "phone": cs.lead_phone,
            "lead_id": cs.lead_id or f"promoted_{case_id}",
            "sheet_row_id": cs.sheet_row_id,
        },
        "lead_replies": lead_replies,
        "max_turns": args.max_turns,
        "evaluation_criteria": {
            "promoted_from": cs.lead_phone,
            "note": args.note or "Promoted from production conversation.",
        },
    }
    existing.append(new_case)
    data["cases"] = existing

    CASES_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    console.print(
        f"[green]✓[/green] Appended {case_id} ({len(lead_replies)} lead replies) "
        f"to {CASES_PATH}."
    )
    console.print(
        "[dim]Re-run `python eval/run_eval.py` to include this case in the "
        "next eval pass.[/dim]"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
