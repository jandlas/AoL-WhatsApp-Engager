"""Render eval-harness results with rich formatting.

Usage::

    python -m tools.eval show [--prompt v3]
    python -m tools.eval history

Forward-looking — the eval harness itself ships in Phase 6. This CLI degrades
gracefully when ``eval/results/`` files don't exist yet: it tells you the
harness hasn't been run and shows the repro command.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

console = Console()

RESULTS_PATH = Path("eval/results/responder_eval.json")
HISTORY_DIR = Path("eval/results/history")
REGRESSION_REPORT = Path("eval/results/regression_report.md")


def _no_results_yet() -> int:
    console.print(
        "[dim]No eval results yet — the eval harness hasn't been run.\n"
        "Run: [bold]python eval/run_eval.py --prompts v1,v2,v3 --cases all[/bold]\n"
        "(Eval harness ships in Phase 6.)[/dim]"
    )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    if not RESULTS_PATH.exists():
        return _no_results_yet()
    try:
        with RESULTS_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        console.print(f"[red]Failed to read {RESULTS_PATH}: {e}[/red]")
        return 1

    # Expected shape (Phase 6 will pin this down):
    #   {"prompt_versions": {"v1": {"persona": 0.8, ...}, "v2": {...}}, ...}
    prompts = data.get("prompt_versions") or data.get("prompts") or {}
    if not prompts:
        console.print(
            f"[yellow]{RESULTS_PATH} exists but has no prompt_versions data.[/yellow]"
        )
        return 0

    target_prompts = [args.prompt] if args.prompt else sorted(prompts.keys())
    table = Table(title="Eval results — per-prompt scores")
    table.add_column("Metric")
    for p in target_prompts:
        table.add_column(p, justify="right")

    # Union of metric names across selected prompts.
    metric_names: list[str] = []
    seen: set[str] = set()
    for p in target_prompts:
        for k in (prompts.get(p) or {}):
            if k not in seen:
                seen.add(k)
                metric_names.append(k)

    for metric in metric_names:
        row = [metric]
        for p in target_prompts:
            score = (prompts.get(p) or {}).get(metric)
            row.append(_fmt_score(score))
        table.add_row(*row)

    console.print(table)

    if REGRESSION_REPORT.exists():
        console.print(
            f"\n[dim]Regression diff vs prior run: {REGRESSION_REPORT}[/dim]"
        )

    return 0


def _fmt_score(score: Any) -> str:
    if score is None:
        return "—"
    if isinstance(score, (int, float)):
        if 0 <= score <= 1:
            return f"{score*100:.0f}%"
        return f"{score}"
    return str(score)


def cmd_history(args: argparse.Namespace) -> int:  # noqa: ARG001
    if not HISTORY_DIR.exists() or not any(HISTORY_DIR.glob("*.json")):
        console.print(
            "[dim]No eval history yet — run the eval to populate "
            "eval/results/history/.[/dim]"
        )
        return 0
    table = Table(title="Eval runs")
    table.add_column("Timestamp", style="dim")
    table.add_column("File")
    table.add_column("Size", justify="right")
    for path in sorted(HISTORY_DIR.glob("*.json"), reverse=True):
        size = path.stat().st_size
        table.add_row(path.stem, str(path), f"{size:,}")
    console.print(table)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.eval",
        description="Render eval-harness results with rich formatting.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_show = sub.add_parser("show", help="Render the latest eval results.")
    p_show.add_argument(
        "--prompt",
        help="Show only one prompt version (e.g. v3). Default: all.",
    )
    p_show.set_defaults(fn=cmd_show)

    p_hist = sub.add_parser("history", help="List historical eval runs.")
    p_hist.set_defaults(fn=cmd_history)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
