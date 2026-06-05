"""Eval harness runner — simulates conversations and scores them.

Usage::

    python eval/run_eval.py --prompts v1,v2,v3 --cases all

For each (case, prompt_version) pair the runner:

1. Seeds the conversation with the templated ``initial_message`` from
   ``config.yaml`` (substituting the lead's name and program).
2. For each scripted lead reply: appends it to history, calls
   :func:`ai_responder.generate_response` to get the coordinator's next turn,
   appends that to history.
3. Stops at ``max_turns`` (sending ``handoff_message`` as the final turn) or
   when scripted replies run out.
4. Scores the LLM-generated coordinator turns (the templated initial and
   handoff messages are not scored — they're not LLM output).

Outputs (all in ``eval/results/``):

- ``responder_eval.md`` — human-readable scores table
- ``responder_eval.json`` — machine-diffable per-prompt + per-case scores
- ``failures.jsonl`` — one line per (case_id, prompt_version, scorer) that failed
- ``failure_analysis.md`` — failures grouped by scorer with pattern hints
- ``history/<ISO-timestamp>.json`` — timestamped snapshot for trend tracking
- ``regression_report.md`` — auto-invoked if a prior responder_eval.json exists
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Make project root importable when running as a script.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rich.console import Console
from rich.table import Table

from config import get_config
from eval import scorers
from modules import ai_responder

console = Console()

CASES_PATH = Path("eval/data/conversation_cases.json")
RESULTS_DIR = Path("eval/results")
HISTORY_DIR = RESULTS_DIR / "history"


# ---------- simulation ----------

def _coordinator_turns_from(history: list[dict]) -> list[str]:
    return [h["text"] for h in history if h.get("role") == "coordinator"]


def simulate_case(case: dict, prompt_version: str, config: Any) -> dict:
    """Simulate one case end-to-end. Returns history + the LLM-generated turns scored."""
    lead = case["lead"]
    name = lead.get("lead_name") or ""
    program = lead.get("program_interest") or ""
    max_turns = int(case.get("max_turns", config.max_turns))

    history: list[dict] = []
    # Initial message — templated, not LLM. Not scored.
    initial = config.initial_message.format(
        name=name or "there", program=program or "an Art of Living program"
    )
    history.append({"role": "coordinator", "text": initial})

    llm_turns: list[str] = []  # what the eval scores

    for lead_reply in case["lead_replies"]:
        history.append({"role": "lead", "text": lead_reply})
        coord_count = sum(1 for h in history if h["role"] == "coordinator")

        if coord_count >= max_turns:
            # Final handoff — templated, not LLM. Not scored.
            history.append({"role": "coordinator", "text": config.handoff_message})
            break

        turns_remaining = max_turns - coord_count
        # If generation fails (rate limit, transient error, etc.), propagate
        # the exception to the runner. The runner will mark this case as
        # `_incomplete` and exclude it from per-scorer aggregation — far
        # more honest than substituting an error string that the scorer
        # then counts as a low-quality response.
        response = ai_responder.generate_response(
            lead=lead,
            history=history,
            turns_remaining=turns_remaining,
            config=config,
            prompt_version=prompt_version,
        )
        history.append({"role": "coordinator", "text": response})
        llm_turns.append(response)

    return {"history": history, "llm_turns": llm_turns}


# ---------- aggregation ----------

def aggregate_per_prompt(per_case_scores: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Aggregate scorer pass-rates across cases.

    Cases marked ``_incomplete`` (generation failed before all turns
    completed) are excluded from the denominator. A separate
    ``_incomplete_n`` counter surfaces in the output so it's never silent.
    """
    complete = {k: v for k, v in per_case_scores.items() if not v.get("_incomplete")}
    incomplete_n = len(per_case_scores) - len(complete)
    n = len(complete)
    if n == 0:
        out: dict[str, Any] = {s: None for s in scorers.SCORER_NAMES}
        out["composite"] = None
        out["_complete_n"] = 0
        out["_incomplete_n"] = incomplete_n
        return out
    out = {}
    for sname in scorers.SCORER_NAMES:
        passed = sum(1 for c in complete.values() if c.get(sname))
        out[sname] = passed / n
    out["composite"] = sum(out[s] for s in scorers.SCORER_NAMES) / len(scorers.SCORER_NAMES)
    out["_complete_n"] = n
    out["_incomplete_n"] = incomplete_n
    return out


# ---------- output writers ----------

def write_markdown(results: dict, out_path: Path) -> None:
    lines = [
        "# Responder Eval Results",
        "",
        f"**Run:** {results['run_timestamp']}  ",
        f"**Cases:** {results['n_cases']}  ",
        f"**Prompts:** {', '.join(results['prompt_versions_run'])}  ",
        f"**LLM provider (active):** `{results['active_provider']}`  ",
        "",
        "## Per-prompt scores",
        "",
    ]
    prompts = results["prompt_versions_run"]
    headers = ["Metric"] + prompts
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "|".join("---" for _ in headers) + "|")
    for sname in list(scorers.SCORER_NAMES) + ["composite"]:
        row = [sname]
        for p in prompts:
            v = results["prompt_versions"][p].get(sname)
            row.append("n/a" if v is None else f"{v*100:.0f}%")
        lines.append("| " + " | ".join(row) + " |")
    # Surface incomplete-case counts per prompt so partial runs are visible
    incomp_row = ["_complete / _incomplete"]
    for p in prompts:
        ag = results["prompt_versions"][p]
        incomp_row.append(f"{ag.get('_complete_n', 0)} / {ag.get('_incomplete_n', 0)}")
    lines.append("| " + " | ".join(incomp_row) + " |")
    # Note which prompts were aborted early (consecutive incomplete cases)
    aborted = [p for p in prompts if results["prompt_versions"][p].get("_aborted")]
    if aborted:
        lines.append("")
        lines.append(
            f"⚠️ **Prompts aborted early** (5+ consecutive incomplete cases): "
            + ", ".join(f"`{p}`" for p in aborted)
        )
    lines.append("")
    lines.append("## Per-case detail")
    lines.append("")
    lines.append("(See `responder_eval.json` for the full per-case scores. "
                 "Failures detail: `failures.jsonl`. Pattern analysis: `failure_analysis.md`.)")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def write_failures_jsonl(failures: list[dict], out_path: Path) -> None:
    with out_path.open("w", encoding="utf-8") as f:
        for fail in failures:
            f.write(json.dumps(fail, ensure_ascii=False) + "\n")


def write_failure_analysis(failures: list[dict], out_path: Path) -> None:
    if not failures:
        out_path.write_text(
            "# Failure Analysis\n\n_No failures recorded in this run. 🎉_\n",
            encoding="utf-8",
        )
        return

    by_scorer: dict[str, list[dict]] = defaultdict(list)
    for f in failures:
        by_scorer[f["scorer"]].append(f)

    lines = [
        "# Failure Analysis",
        "",
        f"_Generated by `eval/run_eval.py`. {len(failures)} total scorer-failures across "
        f"{len({(f['case_id'], f['prompt_version']) for f in failures})} case-prompt pairs._",
        "",
    ]
    for sname, fails in sorted(by_scorer.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"## `{sname}` — {len(fails)} failures")
        lines.append("")
        # Group by prompt version
        by_prompt: dict[str, list[dict]] = defaultdict(list)
        for f in fails:
            by_prompt[f["prompt_version"]].append(f)
        for p, p_fails in sorted(by_prompt.items()):
            lines.append(f"**Prompt `{p}`** — {len(p_fails)} case(s):")
            for f in p_fails:
                lines.append(f"- `{f['case_id']}` ({f.get('language_tag', '?')})")
            lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def write_history_snapshot(results: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = results["run_timestamp"].replace(":", "-").replace("+", "_")
    path = out_dir / f"{stamp}.json"
    path.write_text(
        json.dumps(results, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


# ---------- diff hookup ----------

def maybe_run_diff(curr_results_path: Path) -> Path | None:
    """If there's a prior snapshot to diff against, run diff_runs and return the report path."""
    snapshots = sorted(HISTORY_DIR.glob("*.json")) if HISTORY_DIR.exists() else []
    # Most recent before this run (we just wrote the current run as the latest).
    if len(snapshots) < 2:
        return None
    prev = snapshots[-2]
    curr = snapshots[-1]
    try:
        from eval import diff_runs  # local import to avoid cycle at module load
        return diff_runs.run(prev_path=prev, curr_path=curr)
    except Exception as e:  # noqa: BLE001
        console.print(f"[yellow]Could not auto-run diff: {e}[/yellow]")
        return None


# ---------- main ----------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python eval/run_eval.py",
        description="Run the eval harness against scripted conversation cases.",
    )
    parser.add_argument(
        "--prompts",
        default="v1,v2,v3",
        help="Comma-separated prompt versions to evaluate. Default: v1,v2,v3.",
    )
    parser.add_argument(
        "--cases",
        default="all",
        help="Comma-separated case IDs, or 'all'. Default: all.",
    )
    args = parser.parse_args(argv)

    config = get_config()

    if not CASES_PATH.exists():
        console.print(f"[red]Cases file not found: {CASES_PATH}[/red]")
        return 1
    with CASES_PATH.open(encoding="utf-8") as f:
        data = json.load(f)
    all_cases = data.get("cases") or []

    if args.cases == "all":
        cases = all_cases
    else:
        wanted = {c.strip() for c in args.cases.split(",") if c.strip()}
        cases = [c for c in all_cases if c["id"] in wanted]

    if not cases:
        console.print("[red]No matching cases.[/red]")
        return 1

    prompts = [p.strip() for p in args.prompts.split(",") if p.strip()]
    if not prompts:
        console.print("[red]No prompts specified.[/red]")
        return 1

    # Identify the active LLM provider (just for the metadata in results).
    try:
        from modules.llm_client import active_provider, get_client
        get_client()  # warm cache
        active = active_provider() or "unknown"
    except Exception:  # noqa: BLE001
        active = "unknown"

    console.print(
        f"[bold]Running eval[/bold] · {len(cases)} cases × {len(prompts)} prompts · provider={active}"
    )

    results: dict[str, Any] = {
        "run_timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "n_cases": len(cases),
        "prompt_versions_run": prompts,
        "active_provider": active,
        "prompt_versions": {},
        "per_case": {},
    }
    failures: list[dict] = []
    all_conversations: list[dict] = []  # logs ALL conversations (pass + fail)

    # Bail out a prompt after this many cases in a row generate errors —
    # prevents grinding through quota when the API is rate-limited or down.
    MAX_CONSECUTIVE_INCOMPLETE = 5

    for p in prompts:
        per_case: dict[str, dict[str, Any]] = {}
        consecutive_incomplete = 0
        prompt_aborted = False

        for case in cases:
            try:
                sim = simulate_case(case, p, config)
                llm_turns = sim["llm_turns"]
            except Exception as e:  # noqa: BLE001 — any generation failure marks the case incomplete
                err_msg = str(e)[:200]
                per_case[case["id"]] = {"_incomplete": True, "_error": err_msg}
                all_conversations.append({
                    "case_id": case["id"],
                    "prompt_version": p,
                    "language_tag": case.get("language_tag", ""),
                    "lead_name": case["lead"].get("lead_name", ""),
                    "coordinator_turns": [],
                    "scores": {"_incomplete": True, "_error": err_msg},
                    "all_passed": False,
                })
                consecutive_incomplete += 1
                console.print(
                    f"  [yellow]✗ {p}/{case['id']} INCOMPLETE[/yellow]  "
                    f"[dim]{err_msg[:120]}[/dim]"
                )
                if consecutive_incomplete >= MAX_CONSECUTIVE_INCOMPLETE:
                    console.print(
                        f"  [red bold]aborting prompt {p}: {MAX_CONSECUTIVE_INCOMPLETE} "
                        f"consecutive incomplete cases (provider rate-limited or down)[/red bold]"
                    )
                    prompt_aborted = True
                    break
                continue

            consecutive_incomplete = 0  # reset on success
            case_scores = scorers.score_case(llm_turns, case["lead"].get("lead_name", ""))
            per_case[case["id"]] = case_scores
            all_conversations.append({
                "case_id": case["id"],
                "prompt_version": p,
                "language_tag": case.get("language_tag", ""),
                "lead_name": case["lead"].get("lead_name", ""),
                "coordinator_turns": llm_turns,
                "scores": case_scores,
                "all_passed": all(case_scores.values()),
            })
            for sname, ok in case_scores.items():
                if not ok:
                    failures.append({
                        "case_id": case["id"],
                        "prompt_version": p,
                        "scorer": sname,
                        "language_tag": case.get("language_tag", ""),
                        "lead_name": case["lead"].get("lead_name", ""),
                        "coordinator_turns": llm_turns,
                    })
        results["per_case"][p] = per_case
        results["prompt_versions"][p] = aggregate_per_prompt(per_case)
        if prompt_aborted:
            results["prompt_versions"][p]["_aborted"] = True
        # Console progress
        ag = results["prompt_versions"][p]
        score_parts = []
        for s in scorers.SCORER_NAMES:
            v = ag.get(s)
            score_parts.append(f"{s}=n/a" if v is None else f"{s}={v*100:.0f}%")
        comp = ag.get("composite")
        comp_str = "n/a" if comp is None else f"{comp*100:.0f}%"
        incomp_str = f" [yellow]({ag.get('_incomplete_n',0)} incomplete)[/yellow]" if ag.get("_incomplete_n") else ""
        console.print(
            f"  [cyan]{p}[/cyan]  "
            + "  ".join(score_parts)
            + f"  [bold]composite={comp_str}[/bold]{incomp_str}"
        )

    # Write outputs
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    write_markdown(results, RESULTS_DIR / "responder_eval.md")
    (RESULTS_DIR / "responder_eval.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_failures_jsonl(failures, RESULTS_DIR / "failures.jsonl")
    write_failure_analysis(failures, RESULTS_DIR / "failure_analysis.md")
    # Log every conversation (passing and failing) for inspection / promote-to-case workflows.
    with (RESULTS_DIR / "conversations.jsonl").open("w", encoding="utf-8") as f:
        for conv in all_conversations:
            f.write(json.dumps(conv, ensure_ascii=False) + "\n")
    write_history_snapshot(results, HISTORY_DIR)

    console.print()
    console.print(f"[green]✓[/green] Wrote {RESULTS_DIR}/responder_eval.{{md,json}}")
    console.print(f"[green]✓[/green] Wrote {len(failures)} failure record(s) to {RESULTS_DIR}/failures.jsonl")
    console.print(f"[green]✓[/green] Wrote {RESULTS_DIR}/failure_analysis.md")
    console.print(f"[green]✓[/green] Snapshot saved to {HISTORY_DIR}/")

    diff_path = maybe_run_diff(RESULTS_DIR / "responder_eval.json")
    if diff_path is not None:
        console.print(f"[green]✓[/green] Regression report: {diff_path}")
    else:
        console.print("[dim]No prior run to diff against — regression_report.md unchanged.[/dim]")

    return 0


if __name__ == "__main__":
    sys.exit(main())
