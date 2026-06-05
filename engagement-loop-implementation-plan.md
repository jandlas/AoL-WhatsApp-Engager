# Per-Lead Engagement Loop — Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans to implement task-by-task. Steps use `- [ ]` checkboxes.

**Goal:** Give the engine a real WhatsApp reply loop — detect a lead's replies, respond with context, on a tiered per-lead schedule with quiet hours, and close/flag-for-human when done.

**Architecture:** Pure scheduling/quiet-hours logic in a new `modules/engagement_schedule.py`; real DOM reply-scraping in `modules/whatsapp.py`; per-lead timeline fields on `ConversationState`; an LLM 3-way done-check in `ai_responder`; a `needs_human` Sheet column; the engine's reply poll rewired to a per-lead due-check. Everything downstream of a detected reply (multi-turn, closing, `conversation_log`) already exists.

**Tech stack:** Python 3.9, Playwright (sync API), gspread, existing LLM client. **Tests follow this repo's idiom:** self-contained check functions in `tools/verify_*.py`, run via `.venv/bin/python -m tools.verify_<name>` (no pytest). All commits are **local on branch `reply-engagement-loop`** — never pushed.

**Schedule (logical minutes from an anchor):**
- `await_first` (anchor = initial-message-sent): `5,10,15,20,25,30` then `60,90,120,150,180,210` then `390`; past that → exhausted.
- `engaged` (anchor = our last response): `2,4,…,30`; past that → window expired.
- Quiet hours: a **reply-response** that would land at **≥23:00 or <08:00 IST** is held to **08:00 IST**. The **initial opener is exempt — it always sends immediately**.
- `ENGAGE_INTERVAL_SCALE` env (default `1.0`) multiplies every interval so a live test can compress minutes → seconds.

---

### Task 1: Pure scheduling + quiet-hours logic

**Files:**
- Create: `modules/engagement_schedule.py`
- Create (tests): `tools/verify_engagement.py`

- [ ] **Step 1: Implement `modules/engagement_schedule.py`**

```python
"""Pure per-lead engagement scheduling + quiet-hours logic (no I/O, no LLM).

All datetimes are timezone-aware. "now"/anchors are UTC; quiet hours are
evaluated in IST (fixed UTC+5:30). next_check_at returns the next wall-clock
time to poll a lead's chat, or None when the schedule is exhausted/expired.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
QUIET_START_HOUR = 23  # 11 PM IST — no sends at/after this
QUIET_END_HOUR = 8     # 8 AM IST — sends resume at this

PHASE_AWAIT_FIRST = "await_first"
PHASE_ENGAGED = "engaged"

# Logical-minute offsets from the phase anchor.
_AWAIT_FIRST_OFFSETS = (
    [5, 10, 15, 20, 25, 30]
    + [60, 90, 120, 150, 180, 210]
    + [390]
)
_ENGAGED_OFFSETS = list(range(2, 31, 2))


def _scale() -> float:
    """Interval multiplier; <1 compresses the schedule for testing."""
    try:
        return float(os.getenv("ENGAGE_INTERVAL_SCALE", "1.0"))
    except ValueError:
        return 1.0


def _offsets(phase: str) -> list[int]:
    if phase == PHASE_AWAIT_FIRST:
        return list(_AWAIT_FIRST_OFFSETS)
    if phase == PHASE_ENGAGED:
        return list(_ENGAGED_OFFSETS)
    return []


def next_check_at(phase: str, anchor: datetime, now: datetime) -> datetime | None:
    """Next poll time strictly after `now`, or None if the schedule is done."""
    scale = _scale()
    for off in _offsets(phase):
        t = anchor + timedelta(minutes=off * scale)
        if t > now:
            return t
    return None


def apply_quiet_hours(dt: datetime) -> datetime:
    """Shift a planned send time out of the IST quiet window to 08:00 IST."""
    ist = dt.astimezone(IST)
    if ist.hour >= QUIET_START_HOUR:
        target = (ist + timedelta(days=1)).replace(
            hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0
        )
    elif ist.hour < QUIET_END_HOUR:
        target = ist.replace(
            hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0
        )
    else:
        return dt
    return target.astimezone(dt.tzinfo or timezone.utc)


def in_quiet_hours(dt: datetime) -> bool:
    """True if `dt` falls inside the IST quiet window."""
    h = dt.astimezone(IST).hour
    return h >= QUIET_START_HOUR or h < QUIET_END_HOUR
```

- [ ] **Step 2: Write checks in `tools/verify_engagement.py`**

```python
"""Offline checks for the engagement loop. Run: python -m tools.verify_engagement"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from modules import engagement_schedule as es

IST = es.IST


def check_await_first_progression() -> bool:
    t0 = datetime(2026, 6, 4, 6, 0, tzinfo=timezone.utc)  # 11:30 IST
    # just after t0 → first check at +5m
    nxt = es.next_check_at(es.PHASE_AWAIT_FIRST, t0, t0 + timedelta(seconds=1))
    assert nxt == t0 + timedelta(minutes=5), nxt
    # after 32m → next is the +60m (30-min cadence) boundary
    nxt = es.next_check_at(es.PHASE_AWAIT_FIRST, t0, t0 + timedelta(minutes=32))
    assert nxt == t0 + timedelta(minutes=60), nxt
    # after the final 390m check → exhausted
    assert es.next_check_at(es.PHASE_AWAIT_FIRST, t0, t0 + timedelta(minutes=400)) is None
    return True


def check_engaged_window() -> bool:
    t0 = datetime(2026, 6, 4, 6, 0, tzinfo=timezone.utc)
    nxt = es.next_check_at(es.PHASE_ENGAGED, t0, t0 + timedelta(seconds=1))
    assert nxt == t0 + timedelta(minutes=2), nxt
    assert es.next_check_at(es.PHASE_ENGAGED, t0, t0 + timedelta(minutes=31)) is None
    return True


def check_quiet_hours_shift() -> bool:
    # 23:30 IST → next day 08:00 IST
    late = datetime(2026, 6, 4, 23, 30, tzinfo=IST)
    shifted = es.apply_quiet_hours(late)
    assert shifted.astimezone(IST).hour == 8 and shifted.astimezone(IST).day == 5, shifted
    # 06:00 IST → same day 08:00 IST
    early = datetime(2026, 6, 4, 6, 0, tzinfo=IST)
    assert es.apply_quiet_hours(early).astimezone(IST).hour == 8
    # 14:00 IST → unchanged
    noon = datetime(2026, 6, 4, 14, 0, tzinfo=IST)
    assert es.apply_quiet_hours(noon) == noon
    return True


def check_interval_scale(monkey="ENGAGE_INTERVAL_SCALE") -> bool:
    import os
    os.environ[monkey] = "0.001"
    try:
        t0 = datetime(2026, 6, 4, 6, 0, tzinfo=timezone.utc)
        nxt = es.next_check_at(es.PHASE_ENGAGED, t0, t0 + timedelta(milliseconds=1))
        # 2 logical min * 0.001 = 0.12s
        assert nxt == t0 + timedelta(minutes=2 * 0.001), nxt
    finally:
        del os.environ[monkey]
    return True


CHECKS = [
    ("await_first progression", check_await_first_progression),
    ("engaged window + expiry", check_engaged_window),
    ("quiet-hours shift", check_quiet_hours_shift),
    ("interval scale env", check_interval_scale),
]


def main() -> int:
    failures = 0
    for label, fn in CHECKS:
        try:
            fn()
            print(f"PASS | {label}")
        except Exception as e:  # noqa: BLE001
            print(f"FAIL | {label} | {type(e).__name__}: {e}")
            failures += 1
    print(f"\n{len(CHECKS) - failures}/{len(CHECKS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 3: Run** `.venv/bin/python -m tools.verify_engagement` → expect `4/4 passed`.
- [ ] **Step 4: Commit** `git add modules/engagement_schedule.py tools/verify_engagement.py && git commit -m "feat(engage): pure scheduling + quiet-hours logic"`

---

### Task 2: Real WhatsApp reply scraping

**Files:**
- Modify: `modules/whatsapp.py`
- Modify (tests): `tools/verify_engagement.py`

- [ ] **Step 1: Add the pure dedup helper + state to `modules/whatsapp.py`** (near the other module state)

```python
# phone -> last incoming-message text we already surfaced to the engine
_last_seen_incoming: dict[str, str] = {}


def _decide_new_reply(phone: str, last_bubble_text: str | None,
                      last_bubble_incoming: bool) -> str | None:
    """Return the reply text if the chat's last bubble is a NEW incoming
    message, else None. Dedup is by text vs the last reply surfaced for `phone`.
    Pure — no I/O. Caller updates _last_seen_incoming on a non-None return."""
    if not last_bubble_incoming or not last_bubble_text:
        return None
    if _last_seen_incoming.get(phone) == last_bubble_text:
        return None
    return last_bubble_text
```

- [ ] **Step 2: Replace the stub `scrape_new_replies`** in `modules/whatsapp.py`

```python
# Message bubble selectors (WhatsApp Web internal classes — pragmatic v1).
MESSAGE_ROW_SELECTOR = "div.message-in, div.message-out"
MESSAGE_TEXT_SELECTOR = "span.selectable-text"


def scrape_new_replies(active_phones: list[str]) -> dict[str, str | None]:
    """For each phone, return its latest NEW incoming message or None.

    Opens each chat, reads the LAST message bubble; if it's incoming and unseen,
    returns its text (and records it so it isn't returned again). A re-appeared
    QR raises WhatsAppSessionError (engine self-pauses). Any per-chat DOM miss is
    swallowed to None so one bad chat never breaks the poll.
    """
    if not active_phones:
        return {}
    _, PlaywrightTimeout = _import_playwright()
    page = _ensure_browser()  # raises WhatsAppSessionError if QR is back
    out: dict[str, str | None] = {}

    for phone in active_phones:
        digits = phone.lstrip("+")
        try:
            page.goto(f"{WA_WEB_URL}/send?phone={digits}", timeout=30_000)
            page.wait_for_selector(MESSAGE_INPUT_SELECTOR, timeout=20_000)
            rows = page.locator(MESSAGE_ROW_SELECTOR)
            n = rows.count()
            if n == 0:
                out[phone] = None
                continue
            last = rows.nth(n - 1)
            cls = last.get_attribute("class") or ""
            incoming = "message-in" in cls
            text = None
            if incoming:
                texts = last.locator(MESSAGE_TEXT_SELECTOR)
                if texts.count() > 0:
                    text = texts.last.inner_text().strip()
            reply = _decide_new_reply(phone, text, incoming)
            if reply is not None:
                with _browser_lock:
                    _last_seen_incoming[phone] = reply
            out[phone] = reply
        except WhatsAppSessionError:
            raise
        except Exception:  # noqa: BLE001 — one chat's DOM hiccup must not break the poll
            out[phone] = None
    _browser_state["last_activity"] = time.monotonic()
    return out
```

- [ ] **Step 3: Reset `_last_seen_incoming` in `close_browser` / add to module reset**
In `_close_unlocked()` add `_last_seen_incoming.clear()`.

- [ ] **Step 4: Add `_decide_new_reply` checks to `tools/verify_engagement.py`** (append to CHECKS)

```python
def check_decide_new_reply() -> bool:
    from modules import whatsapp as wa
    wa._last_seen_incoming.clear()
    assert wa._decide_new_reply("+91", "hello", True) == "hello"
    wa._last_seen_incoming["+91"] = "hello"
    assert wa._decide_new_reply("+91", "hello", True) is None      # already seen
    assert wa._decide_new_reply("+91", "next", True) == "next"     # new text
    assert wa._decide_new_reply("+91", "ours", False) is None      # outgoing last
    assert wa._decide_new_reply("+91", None, True) is None         # no text
    return True
```
Add `("_decide_new_reply dedup", check_decide_new_reply)` to CHECKS.

- [ ] **Step 5: Run + commit** `.venv/bin/python -m tools.verify_engagement` (expect `5/5`); `git add -A && git commit -m "feat(whatsapp): real scrape_new_replies (pragmatic v1)"`

---

### Task 3: Per-lead schedule fields on ConversationState

**Files:**
- Modify: `modules/conversation.py`
- Modify (tests): `tools/verify_engagement.py`

- [ ] **Step 1: Add fields to `ConversationState`** (defaults keep old state files loadable via the existing tolerant `from_dict`):

```python
    initial_sent_at: str | None = None   # ISO8601 UTC — anchor for await_first
    last_response_at: str | None = None  # ISO8601 UTC — anchor for engaged
    next_check_at: str | None = None     # ISO8601 UTC — when to next poll this chat
    phase: str = "await_first"           # await_first | engaged
    reply_turns: int = 0                 # lead replies handled (cap 3)
```

- [ ] **Step 2: Add helpers** in `modules/conversation.py`:

```python
def set_schedule(phone: str, *, phase: str | None = None,
                 next_check_at: str | None = None,
                 initial_sent_at: str | None = None,
                 last_response_at: str | None = None) -> ConversationState:
    """Patch scheduling fields for a conversation and persist."""
    state = load_state()
    cs = state[phone]
    if phase is not None:
        cs.phase = phase
    if next_check_at is not None:
        cs.next_check_at = next_check_at
    if initial_sent_at is not None:
        cs.initial_sent_at = initial_sent_at
    if last_response_at is not None:
        cs.last_response_at = last_response_at
    state[phone] = cs
    save_state(state)
    return cs
```

- [ ] **Step 3: Add a roundtrip check** to `tools/verify_engagement.py`:

```python
def check_state_schedule_roundtrip() -> bool:
    from modules.conversation import ConversationState
    cs = ConversationState(lead_phone="+91", phase="engaged", reply_turns=2,
                           next_check_at="2026-06-04T06:00:00+00:00")
    again = ConversationState.from_dict(cs.to_dict())
    assert again.phase == "engaged" and again.reply_turns == 2
    # old state file with none of the new keys still loads
    legacy = ConversationState.from_dict({"lead_phone": "+92"})
    assert legacy.phase == "await_first" and legacy.reply_turns == 0
    return True
```
Add to CHECKS.

- [ ] **Step 4: Run + commit** (expect `6/6`); `git commit -am "feat(state): per-lead engagement schedule fields"`

---

### Task 4: LLM done-check classifier

**Files:**
- Modify: `modules/ai_responder.py`
- Modify (tests): `tools/verify_engagement.py`

- [ ] **Step 1: Add `classify_conversation`** to `modules/ai_responder.py`. Reuse the existing LLM client; build a tiny prompt; map the model's first word to one of three outcomes, defaulting to `continue` on anything unexpected:

```python
RESOLVED, NEEDS_HUMAN, CONTINUE = "resolved", "needs_human", "continue"

_CLASSIFY_INSTRUCTION = (
    "You are triaging a WhatsApp lead conversation. Reply with EXACTLY one "
    "word:\n"
    "  resolved   — the lead's question is answered and they need nothing more\n"
    "  needs_human — the lead asked something requiring a human (refund, "
    "complaint, complex/financial/medical, or explicit ask to talk to a person)\n"
    "  continue   — the conversation is still naturally ongoing\n"
)


def classify_conversation(history: list[dict], client=None) -> str:
    """Return 'resolved' | 'needs_human' | 'continue' for the exchange so far."""
    from modules.llm_client import get_client  # same factory generate_response uses
    client = client or get_client()
    transcript = "\n".join(f"{t['role']}: {t['text']}" for t in history)
    prompt = f"{_CLASSIFY_INSTRUCTION}\nConversation so far:\n{transcript}\n\nOne word:"
    # NB: real signature is client.generate(prompt, *, temperature, max_tokens)
    raw = client.generate(prompt, temperature=0.0, max_tokens=4).strip().lower()
    first = raw.split()[0] if raw else ""
    if first.startswith("resolved"):
        return RESOLVED
    if first.startswith("needs_human") or "human" in raw:
        return NEEDS_HUMAN
    return CONTINUE
```

> Confirmed against `modules/ai_responder.generate_response` (line ~170): `client = get_client(); client.generate(context, temperature=0.7, max_tokens=150)`. The classifier mirrors this exactly, only with `temperature=0.0`, `max_tokens=4`.

- [ ] **Step 2: Add a Stub-backed check** to `tools/verify_engagement.py` — inject a fake client so it's deterministic and offline:

```python
def check_classify_mapping() -> bool:
    from modules import ai_responder as ar

    class FakeClient:
        def __init__(self, word): self.word = word
        def generate(self, prompt, *, temperature=0.0, max_tokens=4): return self.word

    h = [{"role": "lead", "text": "ok thanks"}]
    assert ar.classify_conversation(h, client=FakeClient("resolved")) == ar.RESOLVED
    assert ar.classify_conversation(h, client=FakeClient("needs_human please")) == ar.NEEDS_HUMAN
    assert ar.classify_conversation(h, client=FakeClient("continue")) == ar.CONTINUE
    assert ar.classify_conversation(h, client=FakeClient("???")) == ar.CONTINUE  # default
    return True
```
Add to CHECKS.

- [ ] **Step 3: Run + commit** (expect `7/7`); `git commit -am "feat(responder): LLM 3-way conversation done-check"`

---

### Task 5: `needs_human` Sheet column

**Files:**
- Modify: `modules/sheet_watcher.py`
- Modify: `demo/mock_sheet.py`
- Modify (tests): `tools/verify_sheet_schema.py`

- [ ] **Step 1: Add the column to `ENGINE_COLUMNS`** in `modules/sheet_watcher.py`:

```python
ENGINE_COLUMNS: tuple[str, ...] = (
    ENGINE_STATUS_COLUMN,
    "needs_human",
    "failure_reason",
    "conversation_log",
)
```

- [ ] **Step 2: Add `flag_needs_human`** to `modules/sheet_watcher.py`:

```python
def flag_needs_human(row_id: int, value: str = "yes") -> None:
    """Write the needs_human flag (auto-creating the column if missing)."""
    ws = _get_worksheet()
    headers = _ensure_engine_columns(ws, ws.row_values(1))
    ws.update_cell(row_id, _col_index(headers, "needs_human"), value)
```

- [ ] **Step 3: Add the parity stub** to `demo/mock_sheet.py`:

```python
def flag_needs_human(row_id: int, value: str = "yes") -> None:
    with _lock:
        _state["writes"].setdefault(row_id, {})["needs_human"] = value
```
And add `- ``sheet.flag_needs_human(row_id, value="yes") -> None``` to the `providers.py` docstring API list.

- [ ] **Step 4: Add an offline check** to `tools/verify_sheet_schema.py` (uses the existing FakeWorksheet):

```python
def check_flag_needs_human_writes_column() -> bool:
    ws = FakeWorksheet(headers=["Name", "Mobile"], rows=[["Asha", "9876543210"]])
    _install(ws)
    try:
        sw.flag_needs_human(2)
    finally:
        _teardown()
    assert "needs_human" in ws.headers
    col = ws.headers.index("needs_human") + 1
    assert (2, col, "yes") in ws.cell_writes, ws.cell_writes
    return True
```
Add to its CHECKS list.

- [ ] **Step 5: Run + commit** `.venv/bin/python -m tools.verify_sheet_schema` (expect `9/9`); `git commit -am "feat(sheet): needs_human column + flag_needs_human"`

---

### Task 6: Engine integration — per-lead due-check reply loop

**Files:**
- Modify: `engine.py`

This wires the pieces. No new pure logic, so it's verified by the offline suites above plus the Task 7 live test.

- [ ] **Step 1: On initial send, seed the schedule.** In `_handle_new_lead`, after a successful initial send, set `phase=await_first`, `initial_sent_at=now_utc_iso()`, and `next_check_at = next_check_at(await_first, initial_sent_at, now)`. **The opener is sent immediately and does NOT respect quiet hours** — only subsequent reply-responses do (per user decision). So `_handle_new_lead` keeps its current unconditional send; quiet-hours gating lives only in the reply path (Step 3) and the due-check (Step 2).

- [ ] **Step 2: Replace `_do_poll_replies`** with a per-lead due-check:

```python
def _do_poll_replies(self) -> None:
    from modules import engagement_schedule as es
    now = datetime.now(timezone.utc)
    state = conversation.load_state()
    due = [
        cs.lead_phone for cs in state.values()
        if cs.status == conversation.STATUS_ENGAGED
        and cs.next_check_at is not None
        and datetime.fromisoformat(cs.next_check_at) <= now
        and not es.in_quiet_hours(now)
    ]
    if not due:
        return
    try:
        replies = providers.whatsapp.scrape_new_replies(due)
    except WhatsAppSessionError:
        raise
    except Exception as e:  # noqa: BLE001
        self.emit("poll_replies_error", level="error", message=str(e))
        return
    for phone in due:
        if self.stop_event.is_set():
            return
        reply = replies.get(phone)
        if reply is None:
            self._advance_or_expire(phone)   # Step 4
        else:
            self._handle_lead_reply(phone, reply)  # Step 3
```

- [ ] **Step 3: Extend `_handle_lead_reply`** — after generating & sending the response (reuse existing send path; gate the send time with quiet hours), do:

```python
    # ...existing: add_turn(lead), closing-word short-circuit, generate+send response, add_turn(coordinator)...
    cs = conversation.add_turn(phone, "coordinator", response_text)
    conversation.set_schedule(
        phone, phase=es.PHASE_ENGAGED, last_response_at=now_iso,
        next_check_at=es.next_check_at(es.PHASE_ENGAGED, now, now).isoformat(),
    )
    cs = conversation.bump_reply_turns(phone)  # add this 1-line helper in conversation.py
    verdict = ai_responder.classify_conversation(conversation.history_dicts(cs))
    if verdict == ai_responder.RESOLVED:
        self._close(phone)                       # close, no flag
    elif verdict == ai_responder.NEEDS_HUMAN:
        self._close(phone, needs_human=True)     # close + flag
    elif cs.reply_turns >= 3:
        self._close(phone, needs_human=True)     # cap reached, hand to human
    # else: leave engaged; next_check_at drives the 2-min window
```

- [ ] **Step 4: Add `_advance_or_expire`** — recompute the next check; if the schedule returns None (await_first exhausted OR engaged window expired), close + flag human:

```python
def _advance_or_expire(self, phone: str) -> None:
    from modules import engagement_schedule as es
    cs = conversation.load_state().get(phone)
    if cs is None:
        return
    anchor = datetime.fromisoformat(
        cs.last_response_at if cs.phase == es.PHASE_ENGAGED else cs.initial_sent_at
    )
    nxt = es.next_check_at(cs.phase, anchor, datetime.now(timezone.utc))
    if nxt is None:
        self._close(phone, needs_human=True)   # no reply within the schedule
    else:
        conversation.set_schedule(phone, next_check_at=nxt.isoformat())
```

- [ ] **Step 5: Add `_close(self, phone, needs_human=False)`** — wraps the existing close path (`conversation.close_conversation` + `_write_close_to_sheet`) and, when `needs_human`, also calls `providers.sheet.flag_needs_human(cs.sheet_row_id)`; emit `conversation_closed` with the flag.

- [ ] **Step 6: Add small helpers to `modules/conversation.py`** used above: `bump_reply_turns(phone)`, `history_dicts(cs)` (return `[{"role":.., "text":..}, ...]`), and `now_iso()`/import where needed. Ensure `datetime`/`timezone` imported in `engine.py`.

- [ ] **Step 7: Sanity-compile + offline suites**
Run: `.venv/bin/python -m py_compile engine.py modules/*.py && .venv/bin/python -m tools.verify_engagement && .venv/bin/python -m tools.verify_sheet_schema`
Expected: compile OK; `7/7`; `9/9`.

- [ ] **Step 8: Commit** `git commit -am "feat(engine): per-lead due-check reply loop + close/flag routing"`

---

### Task 7: Live mechanics test + docs

**Files:**
- Modify: `CLAUDE.md`

- [ ] **Step 1: Compressed live test.** Ensure the WhatsApp session is live (`python -m tools.whatsapp_login`). Clear the test lead's `engager_status` so he's eligible. Run the engine continuously with compressed intervals so the multi-hour cadence runs in seconds:

```bash
ENGAGE_INTERVAL_SCALE=0.02 DEMO_MODE=false .venv/bin/python engine.py
```
Reply from the test lead's phone within the (compressed) window; watch `events.jsonl`/stdout for: `lead_replied` → `response_sent` → (more turns) → `conversation_closed`. Then verify the Sheet shows `engager_status` set, `conversation_log` populated, and `needs_human` set iff applicable. Stop with Ctrl-C.

- [ ] **Step 2: Update `CLAUDE.md`** — add a locked-decision note for the `needs_human` column and the engagement-loop behavior (schedule, quiet hours, LLM done-check, 3-turn cap), and a session-log row summarizing the build + live-test outcome.

- [ ] **Step 3: Commit** `git commit -am "docs: engagement loop + needs_human in CLAUDE.md; live test outcome"`

---

## Self-review notes

- **Spec coverage:** scrape (T2) · tiered schedule + quiet hours (T1) · per-lead timeline (T3,T6) · context reply (existing + T6) · LLM done-check (T4,T6) · 3-turn cap + close/flag (T6) · needs_human column (T5) · no-reply→close+flag (T6 Step 4) · live test (T7). ✓
- **Test idiom:** all offline checks are `tools/verify_*.py` PASS/FAIL scripts (repo convention) — no pytest. DOM read in `scrape_new_replies` is validated live (T7), its dedup logic offline (T2).
- **Known v1 limits (accepted):** identical-text-twice de-duped to once; multiple messages between polls → only latest processed; DOM class selectors are fragile (miss → None, logged).
- **Adapt-on-contact:** the `llm_client` call in T4 and the existing send/`generate_response` calls in T6 must mirror the real signatures in `modules/llm_client.py` and `modules/ai_responder.py` — verify against those files when implementing, don't assume.
