"""Cross-run regression detection.

Compares two ``responder_eval.json`` runs (or snapshots in ``eval/results/history/``)
and emits ``eval/results/regression_report.md`` with four sections:

- **New failures** — passed previously, failing now (true regressions)
- **Resolved failures** — failed previously, passing now (improvements)
- **Persistent failures** — failing in both runs (known gaps)
- **New cases** — present in current run but not previous (suite growth)

Usage::

    python eval/diff_runs.py                # compares the two most recent history snapshots
    python eval/diff_runs.py --prev PATH --curr PATH
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Make project root importable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rich.console import Console

console = Console()

RESULTS_DIR = Path("eval/results")
HISTORY_DIR = RESULTS_DIR / "history"
REPORT_PATH = RESULTS_DIR / "regression_report.md"


def _load(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def _scores_set(results: dict) -> dict[tuple[str, str, str], bool]:
    """Flatten per-case scores into ``{(prompt, case, scorer): pass_bool}``."""
    out: dict[tuple[str, str, str], bool] = {}
    per_case = results.get("per_case") or {}
    for prompt, cases in per_case.items():
        for case_id, scores in cases.items():
            for sname, ok in scores.items():
                out[(prompt, case_id, sname)] = bool(ok)
    return out


def run(prev_path: Path, curr_path: Path) -> Path:
    """Generate regression_report.md and return its path."""
    prev = _load(prev_path)
    curr = _load(curr_path)
    prev_scores = _scores_set(prev)
    curr_scores = _scores_set(curr)

    common_keys = set(prev_scores) & set(curr_scores)
    new_keys = set(curr_scores) - set(prev_scores)

    new_failures: list[tuple[str, str, str]] = []
    resolved: list[tuple[str, str, str]] = []
    persistent: list[tuple[str, str, str]] = []

    for key in sorted(common_keys):
        prev_ok = prev_scores[key]
        curr_ok = curr_scores[key]
        if prev_ok and not curr_ok:
            new_failures.append(key)
        elif not prev_ok and curr_ok:
            resolved.append(key)
        elif not prev_ok and not curr_ok:
            persistent.append(key)

    added_passes = sorted(k for k in new_keys if curr_scores[k])
    added_fails = sorted(k for k in new_keys if not curr_scores[k])

    lines = [
        "# Regression Report",
        "",
        f"**Previous run:** `{prev.get('run_timestamp', prev_path.name)}`  ",
        f"**Current run:**  `{curr.get('run_timestamp', curr_path.name)}`  ",
        "",
        f"- New failures: **{len(new_failures)}**  (regressions)",
        f"- Resolved failures: **{len(resolved)}**  (improvements)",
        f"- Persistent failures: **{len(persistent)}**  (known gaps)",
        f"- New cases added (passing): **{len(added_passes)}**",
        f"- New cases added (failing): **{len(added_fails)}**",
        "",
    ]

    def _section(title: str, items: list[tuple[str, str, str]]) -> list[str]:
        if not items:
            return [f"## {title}", "", "_None._", ""]
        out = [f"## {title}", ""]
        for prompt, case_id, sname in items:
            out.append(f"- `{prompt}` · `{case_id}` · `{sname}`")
        out.append("")
        return out

    lines += _section("🔴 New failures (regressions)", new_failures)
    lines += _section("🟢 Resolved failures (improvements)", resolved)
    lines += _section("⚪ Persistent failures (known gaps)", persistent)
    if added_passes:
        lines += _section("➕ New cases added — passing", added_passes)
    if added_fails:
        lines += _section("➕ New cases added — failing", added_fails)

    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")
    return REPORT_PATH


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python eval/diff_runs.py",
        description="Diff two eval runs and emit regression_report.md.",
    )
    parser.add_argument(
        "--prev",
        type=Path,
        help="Path to the previous responder_eval.json (or history snapshot).",
    )
    parser.add_argument(
        "--curr",
        type=Path,
        help="Path to the current responder_eval.json (or history snapshot).",
    )
    args = parser.parse_args(argv)

    if args.prev and args.curr:
        prev_path, curr_path = args.prev, args.curr
    else:
        snapshots = sorted(HISTORY_DIR.glob("*.json")) if HISTORY_DIR.exists() else []
        if len(snapshots) < 2:
            console.print(
                "[yellow]Not enough history snapshots to diff "
                f"(found {len(snapshots)}). Run `python eval/run_eval.py` at least "
                "twice first.[/yellow]"
            )
            return 1
        prev_path, curr_path = snapshots[-2], snapshots[-1]

    out = run(prev_path, curr_path)
    console.print(f"[green]✓[/green] Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
