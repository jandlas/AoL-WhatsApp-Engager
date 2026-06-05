# Architecture

This document is the deep-dive companion to the [README](README.md). It covers the process model, state machines, sequence diagrams, data contracts, and the rationale behind each non-obvious design choice.

---

## Process model

Two independent processes that communicate through files on disk. They start and stop independently — the engine doesn't need the dashboard, the dashboard doesn't need the engine, and either failing doesn't take the other down.

```
┌─────────────────────────────┐         ┌──────────────────────────────┐
│  Engine (python engine.py)  │         │  Dashboard (streamlit app.py)│
│  • polling loop             │         │  • read-only inspection      │
│  • LLM calls                │         │  • subprocess-spawns engine  │
│  • state mutations          │         │    on Start (no shared mem)  │
└────────────┬────────────────┘         └────────────┬─────────────────┘
             │ writes                                │ reads
             ▼                                       ▼
     ┌────────────────────────────────────────────────────┐
     │  events.jsonl   conversation_state.json            │
     │  archive/conversations/*.jsonl                     │
     │  eval/results/*                                    │
     └────────────────────────────────────────────────────┘
                            ▲
                            │ reads
            ┌───────────────┴────────────────┐
            │   CLI tools (python -m tools.*) │
            │   conversations, status, events,│
            │   stats, eval                   │
            └─────────────────────────────────┘
```

**Why file-mediated and not in-memory queues?** Crash resilience and observability. `events.jsonl` is durable — you can SSH into a deployed instance and `tail -f` it. `conversation_state.json` survives engine restarts. The CLI tools and dashboard read the same canonical files, so there's never disagreement about "what's actually happening."

---

## State machine (per conversation)

```mermaid
stateDiagram-v2
    [*] --> new : add_lead()
    new --> engaged : initial sent (add_turn coordinator)
    new --> failed : initial send permanent-failed
    engaged --> engaged : lead reply + AI response (add_turn)
    engaged --> handed_off : max_turns reached → send handoff → close
    engaged --> failed : send failed permanently OR retry-exhausted
    failed --> new : operator runs `tools.conversations retry`
    handed_off --> [*] : after 7 days → archive_closed()
    failed --> [*] : after 7 days → archive_closed()
```

State transitions are implemented in [`modules/conversation.py`](modules/conversation.py). Status changes are written through atomic file replacement (tempfile + `os.replace()`) so a crash mid-write cannot corrupt the state file. `load_state()` caches in memory and invalidates on file mtime change, so the CLI tools and dashboard see consistent state without re-reading on every call.

---

## Engine loop (one cycle)

```mermaid
sequenceDiagram
    autonumber
    participant E as engine.py
    participant S as providers.sheet
    participant C as modules.conversation
    participant W as providers.whatsapp
    participant L as modules.llm_client
    participant Ev as events.jsonl

    Note over E: config hot-reloaded on every iteration
    E->>+S: get_new_leads()  (rows with blank engager_status)
    S-->>-E: list[Lead]  (program resolved)
    loop for each new lead
        E->>C: add_lead(lead, max_turns)
        E->>+W: send_message(phone, initial_message)
        W-->>-E: True or WhatsAppSendError(reason)
        alt success
            E->>C: add_turn(coordinator, initial)
            E->>S: mark_engager_status(row, "engaged")
            E->>Ev: append {type:"initial_sent", ...}
        else transient failure
            E->>Ev: append {type:"send_retry_scheduled", reason}
            Note over E: queued in pending_retries (retry at +60s)
        else permanent failure
            E->>C: mark_failed(phone, reason)
            E->>S: mark_engager_status(row, "failed", reason)
            E->>S: write_conversation_log(row, summary)
            E->>Ev: append {type:"send_failed", reason}
        end
    end

    Note over E: ... reply check cadence ...
    E->>+W: scrape_new_replies(active_phones)
    W-->>-E: {phone: reply_text or None}
    loop for each phone with a reply
        E->>C: add_turn(lead, reply)
        opt config.language == "auto" and not yet detected
            E->>L: detect_language(reply)  [offline via langdetect]
            E->>C: set_detected_language(phone, lang)
        end
        alt conversation maxed out
            E->>+W: send_message(phone, handoff_message)
            W-->>-E: True
            E->>C: close_conversation(phone, "handed_off")
            E->>S: mark_engager_status + write_conversation_log
            E->>Ev: append {type:"conversation_closed"}
        else continue conversation
            E->>+L: generate_response(lead, history, turns_remaining)
            L-->>-E: response_text
            E->>W: send_message(phone, response_text)
            E->>C: add_turn(coordinator, response)
            E->>Ev: append {type:"ai_response_sent"}
        end
    end
    Note over E: adaptive sleep — 5s active / 15s idle
```

Single-threaded. The two cadences (poll new leads, poll replies) are time-driven via `time.monotonic()` checks, not separate threads. Avoids lock complexity and keeps the failure model simple.

---

## LLM client — provider-agnostic Protocol

```mermaid
classDiagram
    class LLMClient {
        <<Protocol>>
        +name: str
        +generate(prompt, *, temperature, max_tokens) str
        +classify(prompt, labels) str
    }
    class GeminiAdapter {
        +name = "gemini"
        -_model: GenerativeModel
        +generate(...)
        +classify(...)
    }
    class ClaudeAdapter {
        +name = "claude"
        -_client: Anthropic
        +generate(...)
        +classify(...)
    }
    class OpenAIAdapter {
        +name = "openai"
        -_client: OpenAI
        -_base_url: str
        +generate(...)
        +classify(...)
        Note: base-URL-configurable
        Note: → Grok / DeepSeek /
        Note: Together / Ollama
    }
    class StubAdapter {
        +name = "stub"
        +generate(...)  [deterministic]
        +classify(...)  [returns labels[0]]
    }
    LLMClient <|.. GeminiAdapter
    LLMClient <|.. ClaudeAdapter
    LLMClient <|.. OpenAIAdapter
    LLMClient <|.. StubAdapter

    class get_client {
        <<factory function>>
        reads LLM_PROVIDER env
        if "auto": tries gemini→claude→openai→stub
        else: instantiates the named adapter
        caches per process
    }
    get_client ..> LLMClient : returns
```

Each adapter **lazy-imports** its vendor SDK inside `__init__` — so installing only one provider's SDK (or none) doesn't break startup. The factory has a worked example in the [README's "Adding a new provider" section](README.md#adding-a-new-provider).

`OpenAIAdapter` is the workhorse for OpenAI-compatible endpoints. Set `OPENAI_BASE_URL` + `OPENAI_MODEL` to point at xAI/Grok, DeepSeek, Together, Mistral compat, or a local Ollama server — no code change required.

---

## Context engineering — what gets injected per turn

Every LLM call assembles a 5-section context block in `modules/ai_responder.py:build_context()`:

```
[PERSONA]
{loaded from prompts/responder_vN.md, with {turns_remaining}/{name}/{program} substituted}

[LEAD CONTEXT]
Lead name: {first name}
Interested in: {resolved program}

[CONVERSATION SO FAR]
Coordinator: Hi {name}! I saw you were interested in...
Lead: How much does it cost?
Coordinator: Great question! Our coordinator will share details when they call...
Lead: When can we connect?

[CONSTRAINT]
You have N messages remaining before a human coordinator calls.
(or: This is the FINAL coordinator message before a human will call.)

[TASK]
Write the next message from the coordinator.
2-3 sentences maximum.
Do not use markdown, bullet points, or formal language.
Tone: warm_and_brief.
Write naturally — like a real text message from a real person.
```

### Why this ordering

Transformers attend more strongly to content near the end of the context window. The ordering puts:

- **PERSONA first** — it frames everything that follows; everything in the conversation should be interpreted *as* the persona.
- **LEAD CONTEXT next** — concise, model-relevant only (first name + resolved program); raw Meta campaign metadata is *not* injected (it's for stats, not the LLM).
- **CONVERSATION SO FAR in the middle** — historical, important but not where the model focuses.
- **CONSTRAINT second-to-last** — dynamic, changes every turn; the model needs to pay attention to "you have 1 message left" right before generating.
- **TASK last** — closest to where generation happens; tells the model exactly what shape its next output should take.

The three prompt versions layer capability progressively. `v1` is persona-only. `v2` adds `{turns_remaining}` so the model paces wrap-up. `v3` adds `{name}` + `{program}` for personalization. The eval harness measures the lift across versions.

---

## Data contracts

### `conversation_state.json`

Active conversation state. Atomic writes (tempfile + `os.replace`). Gitignored.

```json
{
  "+919555000001": {
    "lead_phone": "+919555000001",
    "lead_name": "Ananya",
    "program_interest": "Happiness Program",
    "status": "engaged",
    "turn_count": 2,
    "max_turns": 5,
    "history": [
      {"role": "coordinator", "text": "Hi Ananya! ...", "timestamp": "2026-06-02T07:24:..."},
      {"role": "lead", "text": "How much does it cost?", "timestamp": "..."}
    ],
    "last_updated": "...",
    "sheet_row_id": 2,
    "lead_id": "1234567890123456",
    "detected_language": "english",
    "failure_reason": null,
    "retry_count": 0,
    "closed_at": null
  }
}
```

### `events.jsonl`

Append-only event log. One JSON object per line. Rotated at 10MB → `events.jsonl.1`, `.2`, `.3` (oldest discarded). Gitignored.

```json
{"timestamp": "2026-06-02T07:24:03+00:00", "level": "info", "type": "new_lead_detected", "phone": "+919555000001", "message": "Ananya Iyer • Happiness Program"}
{"timestamp": "2026-06-02T07:24:04+00:00", "level": "info", "type": "initial_sent", "phone": "+919555000001", "message": "Hi Ananya! ..."}
{"timestamp": "2026-06-02T07:24:32+00:00", "level": "info", "type": "lead_replied", "phone": "+919555000001", "message": "How much does it cost?"}
```

Event types: `engine_started`, `engine_stopped`, `housekeeper_ran`, `new_lead_detected`, `initial_sent`, `lead_replied`, `language_detected`, `ai_response_sent`, `handoff_sent`, `conversation_closed`, `send_retry_scheduled`, `send_retry_attempt`, `send_succeeded_on_retry`, `send_failed`, `session_expired`, `rate_limit_pause`, `engine_error`, `sheet_write_error`, plus internal `*_error` variants.

### `archive/conversations/YYYY-MM.jsonl`

Closed conversations older than 7 days, moved here by the daily housekeeper. Permanent retention. Gitignored (per-deployment data). One closed `ConversationState` JSON per line.

### Google Sheet schema (Meta Lead Ads)

The engine reads any name-like and phone-like column, plus whatever Meta columns happen to be present, and writes only three columns of its own. Meta-provided columns are read-only — including Meta's `lead_status`, which the engine treats as an inert passthrough and never modifies.

**Read (when present — all optional except name + phone):**
`id`, `created_time`, `ad_id`, `ad_name`, `adset_id`, `adset_name`, `campaign_id`, `campaign_name`, `form_id`, `form_name`, `is_organic`, `platform`, `full_name`, `email`, `phone`, `lead_status`. Missing optional columns default to empty; program resolution falls back to the default program.

**Required columns (engine refuses to start if missing):**
A **name** column and a **phone** column only — matched tolerantly by header (case/space/punctuation-insensitive): name ← `full_name`/`name`/`Full Name`/`Customer Name`/…, phone ← `phone`/`mobile`/`Phone Number`/`WhatsApp`/…. See `_COLUMN_ALIASES` in `modules/sheet_watcher.py`.

**Written (engine-managed, auto-appended to the header row on first write if missing):**
- `engager_status` — the engine's own flag (distinct from Meta's `lead_status`). Values: `engaged`, `handed_off`, `failed`. The engine processes a row **iff its `engager_status` cell is blank**, then flags it.
- `failure_reason` — populated when status transitions to `failed`.
- `conversation_log` — one-line summary written at conversation close (e.g. `"5 turns, english, handed_off"`).

**Any non-blank `engager_status` makes the engine skip that row** — whether engine-written or typed by the coordinator (e.g. `skip`). This is the coordinator's manual opt-out, and it keeps the engine from re-messaging anyone it has already handled. Meta's `lead_status` plays no part in eligibility.

---

## Failure handling (resilience contract)

### Engine-level: `WhatsAppSessionError`

WhatsApp Web session lost (QR code reappeared) or Playwright not installed. Engine self-pauses 60s, surfaces `session_expired` event everywhere (events.jsonl + stdout + dashboard). Operator scans QR; engine resumes seamlessly on next cycle.

### Lead-level: `WhatsAppSendError(reason)`

Failures are mapped to a typed reason code from the resilience taxonomy. Retry policy is determined by the reason:

| Reason | Detection | Retry policy | Result on permanent failure |
|---|---|---|---|
| `invalid_phone` | "Phone number shared via URL is invalid" DOM | None | `failed/invalid_phone` |
| `not_on_whatsapp` | "Phone number not on WhatsApp" DOM | None | `failed/not_on_whatsapp` |
| `network_timeout` | Playwright `TimeoutError` during navigation | 1 retry after 60s | `failed/network_timeout` |
| `send_confirmation_missing` | Outbound bubble checkmark not seen in 15s | 1 retry after 60s | `failed/send_confirmation_missing` |
| `dom_changed` | Expected selector not found | None — operator escalation | `failed/dom_changed` |

Pending retries are tracked in an in-memory `pending_retries` dict keyed by phone. When the retry time arrives, the engine re-attempts. If the retry also fails, the lead is marked `failed` for real.

**5 consecutive failures across any leads** → engine self-pauses 15 minutes (`rate_limit_pause` event). Counter resets on a successful send.

**Browser crash** (Playwright process exited unexpectedly) → handled inside `modules/whatsapp.py`; browser auto-relaunches on next send attempt.

### Sheet-level: `SheetUnavailableError` / `SheetSchemaError`

`SheetUnavailableError` carries an actionable `remediation` string for the operator. The four failure modes around credentials each have a specific remediation:

| Failure | `remediation` text |
|---|---|
| Credentials file missing | "Create a Google Cloud service account, download its JSON key, and place it at credentials/google-service-account.json..." |
| `GOOGLE_SHEET_ID` not set | "Set GOOGLE_SHEET_ID in .env to the long ID from your Sheet's URL." |
| Service account not shared on the Sheet (403) | "Open the Sheet → click Share → paste this email: {sa_email} → grant Editor access." |
| Sheet not found (404) | "Verify GOOGLE_SHEET_ID matches the long ID in your Sheet's URL." |

`SheetSchemaError` carries `missing_columns: list[str]` and raises at engine startup if any required Meta columns are absent.

---

## Performance posture

Sized for **1 coordinator / 10–30 leads/day / 30–90 LLM calls/day**.

| Optimization | Where | Why |
|---|---|---|
| Offline language detection | `ai_responder.detect_language` uses `langdetect` library | Saves one LLM call per turn |
| Cached detected language | `ConversationState.detected_language` | Detection runs once per conversation, not per turn |
| Adaptive engine sleep | 5s active / 15s idle | Reduces CPU when no leads are in flight |
| Lazy Playwright launch | `modules/whatsapp.py` opens browser on first send | Saves ~400MB RAM until first real send |
| Idle browser close | After `browser_idle_timeout_minutes` | Same — frees memory during quiet hours |
| In-memory state cache | `conversation.load_state` keyed by file mtime | CLI commands + dashboard auto-refresh don't re-read disk |
| Streamlit auto-refresh scoped to Engine tab | `app.py` | Other tabs don't re-render on a timer |
| `tools.stats` 60s cache | Stats computed on-the-fly from `events.jsonl` + archive | Avoids re-scanning on rapid dashboard refresh |
| Provider SDK lazy imports | Each adapter's `__init__` | Missing SDK doesn't break startup |
| Streamlit and Playwright optional | Not in default `requirements.txt` | Demo-mode users skip ~50MB + ~300MB downloads |

### Deliberately not implemented

- **Prompt caching** — at 30–90 calls/day, network latency dominates token cost. Revisit if usage scales past ~1000 calls/day.
- **Async I/O** — single coordinator, single thread; no concurrency to exploit.
- **LRU on `build_context()`** — every turn's context is unique (history grows). No reuse to cache.
- **LLM-as-judge eval** — deterministic scorers only. Subjective qualities (warmth, naturalness) are out of scope; documented in [eval methodology](eval/results/methodology.md).

---

## Where each phase lives

| Phase | Tag | What landed | Files |
|---|---|---|---|
| 1 | `v0.0.1` | Foundation + state machine | `config.{py,yaml}`, `modules/{exceptions,conversation}.py`, `programs.yaml` |
| 2 | `v0.0.2` | I/O providers + mocks | `modules/{sheet_watcher,whatsapp,program_resolver}.py`, `providers.py`, `demo/*` |
| 3 | `v0.0.3` | LLM responder + prompt versions | `modules/{llm_client,ai_responder}.py`, `prompts/responder_v{1,2,3}.txt` |
| 4 | `v0.0.4` | Engine loop | `engine.py` |
| 5 | `v0.0.5` | CLI tooling + dashboard + launchers | `tools/*.py`, `app.py`, `launchers/*` |
| 6 | `v0.0.6` | Eval harness | `eval/{scorers,run_eval,diff_runs,promote_to_case}.py`, `eval/data/conversation_cases.json`, `eval/results/methodology.md` |
| 7 | `v0.0.7` | Documentation | `README.md`, `ARCHITECTURE.md` |
| 8 | `v0.1.0` | Final smoke + tag | — |

Each tag is recoverable: `git checkout v0.0.N`.
