# AoL Lead Engager

> Autonomous WhatsApp lead-engagement agent for NGO coordinators.
> Watches a Google Sheet of ad leads, runs multi-turn AI conversations from a personal WhatsApp number, hands off to a human at the right moment.

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![Eval methodology](https://img.shields.io/badge/eval-deterministic%20scorers-green)](eval/results/methodology.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow)](#license)

---

## Why this exists

An Art of Living coordinator runs Instagram ads. Leads fill out a Meta form; Meta pushes that data into a Google Sheet. The coordinator often can't respond immediately — leads go cold within minutes of expressing interest. The coordinator has **no WhatsApp Business API, no CRM, no server, no engineering team** — just a personal WhatsApp number and a laptop.

This tool bridges that gap: it watches the Sheet, sends the first message within minutes of a lead arriving, holds a short AI-driven conversation that respects the persona's boundaries, and hands off cleanly to the human coordinator after a configurable number of turns.

---

## Architecture

```
                       ┌─────────────────────────────────────┐
                       │   Coordinator's Google Sheet        │
                       │   (Meta Lead Ads schema)            │
                       └───────────────┬─────────────────────┘
                                       │  read new leads / write status
                                       ▼
   ┌──────────────────────────────────────────────────────────────────┐
   │                  ENGINE (python engine.py)                       │
   │                                                                  │
   │  poll new leads ──► program_resolver ──► state machine ──► send  │
   │       ▲                                                      │   │
   │  poll replies ◄──── scrape ◄──── WhatsApp Web (Playwright)   │   │
   │       │                                                      │   │
   │       └────► ai_responder ──► LLMClient ──► Gemini/Claude/   │   │
   │                                              OpenAI/Stub     │   │
   │                                                              │   │
   │                            archive/conversations/ ◄── housekeeper│
   └────────────────────┬───────────────────────────┬─────────────────┘
                        │ events.jsonl              │ conversation_state.json
                        ▼                           ▼
   ┌──────────────────────────┐       ┌─────────────────────────┐
   │ CLI tools (tools/*.py)   │       │ Streamlit dashboard     │
   │  conversations  events   │       │ (optional, app.py)      │
   │  status  stats  eval     │       │ Same files, prettier UI │
   └──────────────────────────┘       └─────────────────────────┘
```

The engine and dashboard are **separate processes** communicating through `events.jsonl` and `conversation_state.json` — closing the dashboard doesn't stop the engine.

---

## Concepts

### Context engineering — `modules/ai_responder.py`

Each LLM call receives a deliberately-ordered 5-section context block:

```
[PERSONA]            ← static for the conversation (from prompts/responder_vN.md)
[LEAD CONTEXT]       ← first name + resolved program (Meta metadata not injected)
[CONVERSATION SO FAR] ← grows each turn
[CONSTRAINT]         ← dynamic: turns remaining, language
[TASK]               ← what to do right now
```

The order matters. Transformers attend more strongly to content near the end of the context window, so `CONSTRAINT` and `TASK` come last — closest to where generation happens. `PERSONA` is first so it frames everything that follows. The full rationale is documented inline in `build_context()`.

### Provider-agnostic LLM layer — `modules/llm_client.py`

The responder never imports a vendor SDK directly. All vendor-specific code lives behind a single `LLMClient` Protocol:

```python
class LLMClient(Protocol):
    name: str
    def generate(self, prompt, *, temperature, max_tokens) -> str: ...
    def classify(self, prompt, labels) -> str: ...
```

Four adapters ship: `GeminiAdapter`, `ClaudeAdapter`, `OpenAIAdapter`, `StubAdapter`. Each lazy-imports its SDK so installing only one provider's SDK doesn't break startup. Swap providers with one env-var change; the rest of the codebase is unaware.

### Hill climbing via the eval harness — `eval/`

Three versioned prompt templates (`v1` → `v2` → `v3`) layer capability progressively: persona-only, then turns-remaining awareness, then name + program personalization. The eval harness simulates each (case × prompt) against five deterministic scorers and emits per-prompt aggregate scores. Cross-run regression detection (`diff_runs.py`) and a production-to-test pipeline (`promote_to_case.py`) make the suite a **living system** — every new failure mode found in production can become a permanent regression test in seconds.

---

## Quickstart

There are two parallel paths — both bring up the same tool. Pick the one that matches your role.

### For developers (CLI-first)

```bash
git clone https://github.com/jandlas/aol-lead-engager.git
cd aol-lead-engager
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Demo mode — no credentials needed, uses synthetic leads + StubAdapter
DEMO_MODE=true LLM_PROVIDER=stub python engine.py --once
```

After a moment, you'll see three synthetic leads detected and three initial messages sent. Then in another terminal:

```bash
python -m tools.conversations list   # see all conversations
python -m tools.status               # engine snapshot
python -m tools.events tail -n 20    # event log
python -m tools.stats --today        # aggregate stats
python -m tools.eval show            # eval results (after running eval/run_eval.py)
```

Run the engine continuously with `python engine.py` (no `--once`). Add `pip install streamlit && streamlit run app.py` for the dashboard.

### For non-technical operators (double-click)

Open the `launchers/` folder in Finder (macOS) or File Explorer (Windows):

1. **One-time setup:** double-click `setup.command` (macOS) or `setup.bat` (Windows). Wait for "✓ Setup complete." See [`launchers/README.md`](launchers/README.md) for the Google Sheets + WhatsApp setup walkthrough.
2. **Every day:** double-click `start_dashboard.command` / `.bat`. Your browser opens to the dashboard.
3. Click **▶ Start** on the Engine tab. The engine begins polling your Sheet.

No terminal commands. Ever.

---

## LLM providers

`LLM_PROVIDER` controls which adapter the responder uses. Default is `auto` — tries Gemini → Claude → OpenAI in order, falls back to Stub if no API key is set.

| Provider | `LLM_PROVIDER` | Env vars (required) | Notes |
|---|---|---|---|
| **Gemini** (Google) | `gemini` | `GEMINI_API_KEY` | Default model `gemini-1.5-flash`; override with `GEMINI_MODEL` |
| **Claude** (Anthropic) | `claude` | `ANTHROPIC_API_KEY` | Default model `claude-sonnet-4-6`; override with `ANTHROPIC_MODEL` |
| **OpenAI** | `openai` | `OPENAI_API_KEY` | Default model `gpt-4o-mini`; override with `OPENAI_MODEL` |
| **xAI / Grok** (via OpenAI compat) | `openai` | `OPENAI_API_KEY`, `OPENAI_BASE_URL=https://api.x.ai/v1`, `OPENAI_MODEL=grok-2-latest` | Drop-in via OpenAI-compatible endpoint |
| **DeepSeek** (via OpenAI compat) | `openai` | `OPENAI_API_KEY`, `OPENAI_BASE_URL=https://api.deepseek.com/v1`, `OPENAI_MODEL=deepseek-chat` | Drop-in via OpenAI-compatible endpoint |
| **Local Ollama** | `openai` | `OPENAI_API_KEY=ollama` (any non-empty value), `OPENAI_BASE_URL=http://localhost:11434/v1`, `OPENAI_MODEL=llama3.1` | Run a local model with no cloud dependency |
| **Stub** (offline) | `stub` | none | Deterministic templated responses; useful for testing without credentials |

### Adding a new provider

Adding a first-class provider is a ~25-line adapter and one factory entry. Here's a worked `GrokAdapter` example (xAI also works via the `openai` adapter pattern shown above, but a first-class adapter is cleaner once xAI's native SDK stabilizes):

```python
# modules/llm_client.py

class GrokAdapter:
    """xAI Grok via xai_sdk."""

    name = "grok"

    def __init__(self) -> None:
        try:
            from xai_sdk import Client  # hypothetical SDK
        except ImportError as e:
            raise GenerationError("xai-sdk not installed.") from e
        api_key = os.getenv("XAI_API_KEY", "").strip()
        if not api_key:
            raise GenerationError("XAI_API_KEY is not set.")
        self._client = Client(api_key=api_key)
        self._model = os.getenv("XAI_MODEL", "grok-2-latest")

    def generate(self, prompt, *, temperature=0.7, max_tokens=150):
        def call() -> str:
            r = self._client.chat.completions.create(
                model=self._model,
                messages=[{"role": "user", "content": prompt}],
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return r.choices[0].message.content.strip()
        return _retry_with_backoff(call)

    def classify(self, prompt, labels):
        return _classify_via_generate(self, prompt, labels)


# Add to the factory:
_PROVIDER_ADAPTERS = {
    "gemini": GeminiAdapter,
    "claude": ClaudeAdapter,
    "openai": OpenAIAdapter,
    "grok": GrokAdapter,     # ← new
    "stub": StubAdapter,
}
```

That's the entire integration. No changes to `ai_responder.py`, `engine.py`, prompts, eval, or UI. The Protocol is the contract.

---

## Configuration reference (`config.yaml`)

All fields below are coordinator-editable; changes apply within one engine iteration (mtime hot-reload).

| Field | Type | Purpose |
|---|---|---|
| `initial_message` | string template | Sent the moment a new lead arrives. Placeholders: `{name}`, `{program}`. |
| `persona` | multi-line string | AI persona used by `responder_v1`/`v2`/`v3`. Defines tone and constraints. |
| `max_turns` | int | Max coordinator turns (including the initial message) before handoff. |
| `tone` | enum | `warm_and_brief` / `formal` / `energetic`. Passed into the `[TASK]` section. |
| `language` | enum | `auto` (detect via langdetect, cached per conversation) / `english` / `hindi` / `hinglish`. |
| `handoff_message` | string | Sent when `max_turns` is reached. Not LLM-generated. |
| `poll_interval_minutes` | int | How often the engine polls the Sheet for new leads. |
| `reply_check_interval_minutes` | int | How often the engine polls WhatsApp for new replies. |
| `active_prompt_version` | enum | Which persona template to use: `v1` / `v2` / `v3`. |
| `browser_idle_timeout_minutes` | int | Playwright closes the Chrome browser after this many minutes of no send. |
Lead eligibility is **not** configured in `config.yaml`. The engine flags each
row it handles in its own `engager_status` column (`engaged` / `handed_off` /
`failed`) and only processes rows whose `engager_status` cell is **blank**. To
skip a row by hand, type anything into its `engager_status` cell. Meta's own
`lead_status` column (if present) is never read or modified. The Sheet itself
needs only a **name** column and a **phone** column — matched tolerantly by
header (e.g. `Name`, `Full Name`, `Mobile`, `Phone Number`, `WhatsApp`); all
other columns are optional.

Program-name resolution is configured in `programs.yaml` — a separate file the coordinator edits when launching new campaigns, with regex patterns matched against `ad_name` → `form_name` → `campaign_name`.

---

## Eval harness

The eval suite is built as a **living system** — see [`eval/results/methodology.md`](eval/results/methodology.md) for the full methodology. Quick summary:

- **20 scripted conversation cases** (10 English / 5 Hindi / 5 Hinglish) cover fee-asker, schedule-asker, alumni, hesitant, skeptical, short-reply, off-topic, stacked-questions, pushy, and long-reply scenarios.
- **5 deterministic scorers** test the rules the persona requires (no LLM-judge):
  - `persona_adherence` — no fee/price/discount keywords (EN+HI+Hinglish)
  - `brevity` — ≤50 words per message
  - `no_false_promises` — no guarantee language, concrete times, or specific dates
  - `callback_mentioned` — at least one coordinator turn signals a human will follow up
  - `name_used` — the lead's name appears at least once across coordinator turns

Run, diff, and grow:

```bash
# Full eval (all 20 cases × 3 prompt versions)
python eval/run_eval.py --prompts v1,v2,v3 --cases all

# Output: responder_eval.{md,json} + failures.jsonl + failure_analysis.md
#         + ISO-timestamped snapshot in eval/results/history/
# On 2nd+ run: auto-emits regression_report.md vs the prior snapshot.

# Manual diff between two snapshots
python eval/diff_runs.py --prev eval/results/history/A.json --curr eval/results/history/B.json

# Promote a real production conversation into a permanent regression test
python eval/promote_to_case.py --phone +91... --lang english --note "fee re-asker"
```

**No fabricated numbers** are committed — `responder_eval.md`/`.json`, `regression_report.md`, and `failure_analysis.md` ship as `RUN TO POPULATE` placeholders. Real numbers appear once you run the harness with a real provider key.

---

## Operational resilience

Two failure surfaces are handled explicitly. Full contract in [`ARCHITECTURE.md`](ARCHITECTURE.md).

**WhatsApp session:** Scan the QR code **once**; the persistent Chrome profile (`~/.aol-coordinator-chrome`) keeps the session indefinitely. If WhatsApp invalidates the session, the engine self-pauses and surfaces a clear "scan QR to reconnect" message everywhere — no leads are lost.

**Per-lead failures:**

| Failure | Retry policy |
|---|---|
| Invalid phone format | None — mark `failed/invalid_phone`, move on |
| Number not on WhatsApp | None — mark `failed/not_on_whatsapp`, move on |
| Network timeout | 1 retry after 60s; if retry fails, mark `failed/network_timeout` |
| Send confirmation missing | 1 retry after 60s; if retry fails, mark `failed/send_confirmation_missing` |
| 5 consecutive failures across leads | Engine pauses 15 min (rate-limit defense) |
| Browser crashed mid-send | Auto-relaunched on next send attempt |
| DOM selector broke (WA changed UI) | None — mark `failed/dom_changed` for operator escalation |

Every failure is logged to `events.jsonl`, recorded in `conversation_state.json` with a `failure_reason`, written to the Sheet's `failure_reason` column, surfaced in the dashboard's Failed filter, and retryable via `python -m tools.conversations retry <phone>`.

---

## Project structure

```
.
├── engine.py                   # The autonomous loop
├── app.py                      # Optional Streamlit dashboard
├── config.py / config.yaml     # Config layer (mtime hot-reload)
├── programs.yaml               # ad/form/campaign → program mapping
├── providers.py                # DEMO_MODE switch for sheet + whatsapp
│
├── modules/                    # Core engine modules
│   ├── conversation.py         # State machine with atomic writes
│   ├── exceptions.py           # Typed engine-/lead-level exceptions
│   ├── sheet_watcher.py        # gspread + Meta Lead Ads schema
│   ├── program_resolver.py     # Regex-based program resolution
│   ├── whatsapp.py             # Lazy Playwright + session detection
│   ├── llm_client.py           # LLMClient Protocol + 4 adapters
│   └── ai_responder.py         # 5-section context engineering
│
├── tools/                      # CLI tooling (load-bearing surface)
│   ├── conversations.py / status.py / events.py / stats.py / eval.py
│
├── prompts/
│   └── responder_v1.md … v8.md
│
├── eval/                       # Eval harness as a living system
│   ├── data/conversation_cases.json    # 20 scripted cases
│   ├── scorers.py                      # 5 deterministic scorers
│   ├── run_eval.py / diff_runs.py / promote_to_case.py
│   └── results/                        # methodology.md + placeholder reports
│
├── launchers/                  # Double-click setup + run for non-technical operators
│   └── setup.{command,bat} / start_dashboard.{command,bat} / README.md
│
├── demo/                       # Mock providers + synthetic data
│   └── mock_sheet.py / mock_whatsapp.py / synthetic_leads.json / synthetic_replies.json
│
├── archive/conversations/      # Closed conversations by month (gitignored)
├── credentials/                # OAuth user token (user_token.json, gitignored)
│
└── ARCHITECTURE.md             # State machines, sequence diagrams, data contracts
```

---

## Local-only `.gitignored` files

These are created at runtime and never committed:

| Path | Purpose |
|---|---|
| `.env` | Provider keys + Sheet ID + OAuth client ID/secret |
| `credentials/*.json` | OAuth user token (`user_token.json`) |
| `conversation_state.json` | Live conversation state (atomic writes) |
| `events.jsonl` (+ `.1`, `.2`, `.3` rotation) | Append-only event log |
| `archive/conversations/*.jsonl` | Monthly archives of closed conversations |
| `.aol-coordinator-chrome/` | Persistent Chrome profile for WhatsApp Web |
| `.housekeeper_last_run` | Daily housekeeper timestamp |
| `eval/results/failures.jsonl` | Per-run failure details |

---

## License

MIT.

---

## Author

Sri Lasya Jandhyala — [@jandlas](https://github.com/jandlas)
