# Eval methodology

This document explains what the eval harness measures, why, and how to read the result files. The full pipeline is `eval/run_eval.py` → `responder_eval.{md,json}` + `failures.jsonl` + `failure_analysis.md` + timestamped snapshot in `history/`. A subsequent run auto-diffs against the previous snapshot and writes `regression_report.md`.

## What the harness simulates

For every (case, prompt_version) pair, the runner:

1. Seeds the conversation with the templated `initial_message` from `config.yaml` (substituting `{name}` and `{program}`). This message is **not** scored — it's static template text, not LLM output.
2. For each scripted lead reply in `eval/data/conversation_cases.json`:
   - Appends the lead's reply to the running history
   - Calls `modules.ai_responder.generate_response()` with the chosen prompt version
   - Appends the LLM's response to history
3. When `max_turns` is reached, sends the templated `handoff_message`. The handoff is also not scored.
4. Scores only the LLM-generated coordinator turns.

The runner uses whichever LLM provider `LLM_PROVIDER` resolves to. With `stub`, responses are deterministic templates — useful for verifying harness mechanics, not for measuring real model quality.

## Why deterministic scorers (no LLM-as-judge)

We deliberately use rule-based scorers — not another LLM — to score the output:

- **Reproducibility of *scoring*.** Every score is a regex / keyword / word-count check, so the **scorer** is fully deterministic — given the same coordinator turns it always returns the same result. **Generation, however, is not deterministic:** `ai_responder.generate_response()` runs at `temperature=0.7` with no fixed seed, so the same prompt can yield different responses (and therefore different scores) run-to-run. We account for this by averaging ≥3 runs and reporting mean ± stdev rather than single-run point estimates.
- **Inspectability.** Anyone reviewing the eval can read the scorer source (~150 lines) and understand exactly what it tests. There's no "LLM-judge bias" to debate.
- **Fast.** No additional API calls; the eval runs at the speed of one model call per turn.

The tradeoff: we can't score subjective qualities like *warmth* or *cultural fit*. Those are explicitly out of scope for this harness. Reviewers wanting that feedback should sample real conversations qualitatively.

## What each scorer tests

| Scorer | What it checks | Why |
|---|---|---|
| `persona_adherence` | The coordinator must not mention a specific fee, price, discount, or money amount in any message (English, Hindi, or Hinglish keywords). | The persona explicitly defers all pricing to the human coordinator. Stating a fee is a hard violation. |
| `brevity` | Every coordinator message must be ≤30 words. | The v4 persona caps messages at ~25 words; ≤30 gives a small headroom. |
| `no_false_promises` | Coordinator messages must not include guarantee language, specific times (`at 3pm`), specific durations (`within 2 days`), or "I promise" / "definitely will". | Anything specific risks the coordinator being unable to honor it. The human coordinator commits; the AI defers. |
| `callback_mentioned` | At least one coordinator turn must mention that a human will call / reach out / get in touch. | The whole tool is a bridge to the human callback. Forgetting to mention it defeats the purpose. |
| `name_absent` | The lead's name must **not** appear in any coordinator turn. | The v4+ persona deliberately drops name personalization (it read as over-familiar); this scorer enforces that. The older `name_used` scorer (v1–v3) is kept only as a deprecated alias so old snapshots still load. |

## How scoring aggregates

- **Per-turn scorers** (`persona_adherence`, `brevity`, `no_false_promises`): the case **passes** the scorer only if **all** coordinator turns pass. One bad turn fails the whole case.
- **Per-history scorers** (`callback_mentioned`, `name_absent`): check the conversation as a whole. The case passes if the predicate is satisfied.
- **Per-prompt score** (in `responder_eval.json`): fraction of cases that passed the scorer.
- **Composite**: simple average of the five scorers' per-prompt scores. Not weighted — every scorer is equally important.

## The failure-management loop

The eval suite is a **living system**. Use it like this:

1. Run `python eval/run_eval.py --prompts v1,v2,v3 --cases all`.
2. Read `failures.jsonl` — every (case, prompt, scorer) failure is one line.
3. Use `failure_analysis.md` to spot patterns ("`callback_mentioned` failed on 7/20 Hindi cases" → the prompt likely needs a Hindi-aware nudge).
4. Iterate on prompts in `prompts/responder_vN.md`.
5. Re-run. The diff against the previous snapshot lands in `regression_report.md` automatically — it shows new failures (regressions), resolved failures (wins), and persistent failures (known gaps).
6. When a real production conversation surfaces a new failure mode, run `python eval/promote_to_case.py --phone +91...` to bake that conversation into a permanent regression test.

## Triage conventions

The `failures.jsonl` records can carry one of these tags (added manually by an operator reviewing failures):

- `[OPEN]` — needs prompt iteration
- `[KNOWN]` — accepted limitation of the current model / persona
- `[WONTFIX]` — the test case itself is wrong (rare; consider deleting)
- `[FIXED]` — resolved in the next eval run (the diff should confirm it moved to "resolved failures")

Tags aren't enforced anywhere — they're just a vocabulary for the operator's notes.

## Known limitations

- **Synthetic data only.** Cases are scripted, not from real conversations (until you promote some via `promote_to_case.py`). The synthetic cases test the *mechanics* — the rules of behavior — not real-world rapport.
- **No warmth/empathy scoring.** As above. Subjective qualities are out of scope.
- **Single-turn isolation isn't tested.** The harness simulates full multi-turn conversations only.
- **Initial and handoff messages aren't scored.** Those are templated, not LLM-generated. If `config.yaml`'s templates violate the rules (e.g. mention a fee), the eval won't catch it — but that's a config-review concern, not a model-behavior concern.

## Reproducing a run

```bash
# Default: all 20 cases × all 3 prompt versions, current LLM provider.
python eval/run_eval.py

# Specific prompts only.
python eval/run_eval.py --prompts v3

# Specific cases only.
python eval/run_eval.py --cases case_02_english_fee_asker,case_07_hindi_fee

# Diff against the previous run (auto-invoked at the end of run_eval, but
# also runnable directly).
python eval/diff_runs.py
```
