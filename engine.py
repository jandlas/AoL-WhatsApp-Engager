"""Engine — the autonomous loop.

Runs as a standalone process (``python engine.py``) or as a subprocess from
the optional Streamlit dashboard. Reads/writes only through
:mod:`providers.sheet` and :mod:`providers.whatsapp` — never imports vendor
modules directly. Generates messages via :mod:`modules.ai_responder` (which in
turn calls :mod:`modules.llm_client` via the provider-agnostic interface).

Cadence
-------
Single thread. Two interleaved cadences (driven by ``time.monotonic()``):

- Poll for new leads every ``poll_interval_minutes``
- Check for replies on a per-lead schedule: each engaged conversation carries
  its own ``next_check_at`` (computed by :mod:`modules.engagement_schedule`),
  and ``_do_poll_replies`` cheaply scans for due leads on a short floor
  (``REPLY_POLL_FLOOR_SECONDS``, ~5s). The legacy fixed
  ``reply_check_interval_minutes`` cadence no longer governs reply polling.

**Adaptive sleep**: 5s when there are active conversations or pending retries,
15s when fully idle. Reduces CPU draw when the coordinator's day is quiet.

Failure handling
----------------
Implements the resilience contract documented in ``CLAUDE.md``:

- **Permanent failures** (``invalid_phone``, ``not_on_whatsapp``, ``dom_changed``):
  no retry → mark lead ``failed`` → write Sheet ``failure_reason`` +
  ``conversation_log`` → move on
- **Transient failures** (``network_timeout``, ``send_confirmation_missing``,
  ``wa_5xx``): one retry scheduled at +60s via the ``pending_retries`` dict;
  if the retry also fails, mark ``failed``
- **5 consecutive failures** across leads: 15-minute engine pause (rate-limit defense)
- **Session expiry** (:class:`WhatsAppSessionError`): engine pauses, emits a
  ``session_expired`` event; the coordinator scans the QR; engine recovers
- **Browser crash**: handled inside :mod:`modules.whatsapp` by auto-relaunch
  on next send

Every event is appended as JSON to ``events.jsonl`` (rotated at 10MB, last 3
kept) **and** pretty-printed to stdout via ``rich`` for the CLI surface. The
dashboard tails the same file — there is no in-memory cross-process queue.

Housekeeper
-----------
On startup and once per day (timestamp in ``.housekeeper_last_run``), calls
``conversation.archive_closed(7)`` to move closed conversations older than 7
days into ``archive/conversations/YYYY-MM.jsonl``. Keeps the active state
file bounded; full history preserved in the archive.

Known limitation
----------------
``pending_retries`` is in-memory only. If the engine dies during a
response-retry window, that specific response is lost — the lead stays in
``engaged`` state with their last reply visible but no coordinator follow-up.
Acceptable for v0.1; could be made durable in a future phase.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import providers
from config import get_config, get_demo_mode
from modules import ai_responder, conversation
from modules.exceptions import (
    GenerationError,
    SheetAuthRequiredError,
    SheetUnavailableError,
    WhatsAppSendError,
    WhatsAppSessionError,
)

logger = logging.getLogger(__name__)

# ---------- constants ----------

EVENTS_PATH = Path("events.jsonl")
HOUSEKEEPER_TS_PATH = Path(".housekeeper_last_run")

MAX_EVENTS_FILE_SIZE = 10_000_000  # 10 MB
EVENT_ROTATION_KEEP = 3  # events.jsonl, .1, .2, .3

# Per-failure-mode retry policy from the resilience contract.
PERMANENT_FAILURES: frozenset[str] = frozenset(
    {"invalid_phone", "not_on_whatsapp", "dom_changed"}
)
TRANSIENT_FAILURES: frozenset[str] = frozenset(
    {"network_timeout", "send_confirmation_missing", "wa_5xx"}
)

MAX_CONSECUTIVE_FAILURES = 5

# Closing-signal detection. When the lead's reply is purely a closing
# acknowledgement, the engine short-circuits — no LLM call, no closing
# message back, conversation just ends. Keeps things human; nobody
# needs a "thanks for chatting!" after they've said "ok thanks".
#
# Match rule: after stripping punctuation/whitespace, the entire message
# must be in this set. English-only by design — Hindi/Hinglish closing
# tokens and emoji are deliberately not matched here.
_CLOSING_TOKENS: frozenset[str] = frozenset(
    {
        "ok", "okay",
        "thanks", "thank you",
        "ok thanks", "okay thanks", "ok thank you", "okay thank you",
        "got it", "noted", "sure", "alright",
        "bye", "goodbye",
        "will wait", "will wait for the call", "i will wait",
        "ok will wait", "okay will wait",
    }
)


def _is_closing_statement(text: str) -> bool:
    """Return True if the lead's reply is a pure closing acknowledgement.

    Conservative by design: a substantive question or new topic must
    never match, even if it contains a closing word. The whole stripped
    reply must itself be a closing token. English-only — Hindi/Hinglish
    closes and emoji are intentionally not matched here.
    """
    if not text:
        return False
    import re as _re
    norm = text.strip().lower()
    if not norm:
        return False
    # Collapse punctuation to spaces, then collapse whitespace.
    norm = _re.sub(r"[!?.,;:\"'`~\-_/\\()\[\]{}]+", " ", norm)
    norm = _re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return False
    return norm in _CLOSING_TOKENS


def _parse_iso_utc(s: str) -> datetime:
    """Parse an ISO-8601 timestamp, coercing offset-naive values to UTC.

    The engagement schedule writes timezone-aware UTC isoformats, but a
    malformed, legacy, or hand-edited ``next_check_at`` could be offset-naive.
    Comparing a naive datetime against an aware ``now`` raises ``TypeError``,
    so we normalise here. Callers that must tolerate garbage values should
    still wrap this in try/except (see ``_do_poll_replies``).
    """
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


RATE_LIMIT_PAUSE_SECONDS = 15 * 60
SESSION_RECHECK_AFTER_SECONDS = 60
TRANSIENT_RETRY_DELAY_SECONDS = 60

HOUSEKEEPER_ARCHIVE_AGE_DAYS = 7
HOUSEKEEPER_INTERVAL_SECONDS = 24 * 3600


# ---------- pending-retry bookkeeping ----------

@dataclass
class PendingRetry:
    """A send attempt scheduled for one retry after a transient failure."""

    phone: str
    kind: str  # "initial" | "response" | "handoff"
    lead: dict = field(default_factory=dict)
    retry_at: float = 0.0  # monotonic time
    attempt: int = 1


# ---------- main engine class ----------

class Engine:
    """The autonomous loop. Stateful; one instance per process."""

    def __init__(self, stop_event: threading.Event | None = None) -> None:
        self.stop_event = stop_event or threading.Event()
        self.config = get_config()
        self.demo_mode = get_demo_mode()
        self.consecutive_failures = 0
        self.engine_paused_until_monotonic = 0.0
        self.last_new_leads_poll = 0.0
        self.last_replies_poll = 0.0
        self.pending_retries: dict[str, PendingRetry] = {}
        self._console: Any = None  # lazy rich Console; False if rich missing

    # ---------- event emission ----------

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def emit(self, type_: str, level: str = "info", **fields: Any) -> None:
        """Emit one structured event to both ``events.jsonl`` and stdout."""
        event = {
            "timestamp": self._now_iso(),
            "level": level,
            "type": type_,
            **fields,
        }
        self._emit_to_file(event)
        self._emit_to_stdout(event)

    def _emit_to_file(self, event: dict) -> None:
        try:
            if EVENTS_PATH.exists() and EVENTS_PATH.stat().st_size > MAX_EVENTS_FILE_SIZE:
                self._rotate_event_log()
            with EVENTS_PATH.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001 — last-resort logging
            print(f"[engine] failed to write event: {e}", file=sys.stderr)

    @staticmethod
    def _rotate_event_log() -> None:
        """Shift ``events.jsonl.N → .N+1``, dropping the oldest beyond ``EVENT_ROTATION_KEEP``."""
        # Walk from largest index down, so we don't overwrite as we shift.
        for i in range(EVENT_ROTATION_KEEP, 0, -1):
            src = Path(f"events.jsonl.{i}")
            dst = Path(f"events.jsonl.{i + 1}")
            if not src.exists():
                continue
            if i == EVENT_ROTATION_KEEP:
                # Oldest kept slot — discard if it overflows.
                try:
                    src.unlink()
                except OSError:
                    pass
            else:
                try:
                    src.rename(dst)
                except OSError:
                    pass
        try:
            EVENTS_PATH.rename(Path("events.jsonl.1"))
        except OSError:
            pass

    def _emit_to_stdout(self, event: dict) -> None:
        if self._console is None:
            try:
                from rich.console import Console

                self._console = Console()
            except ImportError:
                self._console = False

        level = event["level"]
        t = event["timestamp"][11:19]
        phone = event.get("phone", "")
        msg_short = (event.get("message") or "")[:100]

        # Extra fields worth surfacing inline
        extras: list[str] = []
        for key in ("failure_reason", "attempt", "moved"):
            if key in event:
                extras.append(f"{key}={event[key]}")
        extra = " ".join(extras)

        if self._console is False:
            # Plain-text fallback when rich isn't installed.
            print(
                f"{t} {level.upper():<7} {event['type']:<27} {phone:<16} "
                f"{msg_short} {extra}"
            )
            return

        color = {
            "error": "red",
            "warning": "yellow",
            "info": "cyan",
            "debug": "dim",
        }.get(level, "white")
        self._console.print(
            f"[dim]{t}[/dim] "
            f"[{color}]{event['type']:<27}[/{color}] "
            f"[bold]{phone:<16}[/bold] "
            f"{msg_short} "
            f"[dim]{extra}[/dim]"
        )

    # ---------- housekeeper ----------

    def maybe_run_housekeeper(self) -> None:
        """Run ``conversation.archive_closed`` if it hasn't run in 24+ hours."""
        try:
            last_run = float(HOUSEKEEPER_TS_PATH.read_text().strip())
        except (OSError, ValueError):
            last_run = 0.0
        now_wall = time.time()
        if (now_wall - last_run) < HOUSEKEEPER_INTERVAL_SECONDS:
            return
        try:
            moved = conversation.archive_closed(
                older_than_days=HOUSEKEEPER_ARCHIVE_AGE_DAYS
            )
        except Exception as e:  # noqa: BLE001
            self.emit("housekeeper_error", level="warning", message=str(e))
            return
        self.emit(
            "housekeeper_ran",
            level="info",
            message=(
                f"archived {moved} conversation(s) older than "
                f"{HOUSEKEEPER_ARCHIVE_AGE_DAYS} days"
            ),
            moved=moved,
        )
        try:
            HOUSEKEEPER_TS_PATH.write_text(str(now_wall))
        except OSError as e:
            self.emit(
                "housekeeper_error",
                level="warning",
                message=f"failed to write housekeeper timestamp: {e}",
            )

    # ---------- main loop ----------

    def run(self) -> None:
        self.emit(
            "engine_started",
            level="info",
            message=(
                f"DEMO_MODE={self.demo_mode} "
                f"active_prompt={self.config.active_prompt_version} "
                f"max_turns={self.config.max_turns}"
            ),
        )
        self.maybe_run_housekeeper()

        while not self.stop_event.is_set():
            now = time.monotonic()
            try:
                # Reload config so coordinator edits take effect without restart.
                self.config = get_config()

                if self._engine_paused(now):
                    sleep_for = min(self._pause_remaining(now), 5.0)
                else:
                    if self._poll_new_leads_due(now):
                        self._do_poll_new_leads()
                        self.last_new_leads_poll = now

                    if self._poll_replies_due(now):
                        self._do_poll_replies()
                        self.last_replies_poll = now

                    self._process_pending_retries(now)
                    self._maybe_close_idle_browser()
                    sleep_for = self._adaptive_sleep_seconds()
            except WhatsAppSessionError as e:
                self.emit(
                    "session_expired",
                    level="error",
                    message=str(e),
                )
                self.engine_paused_until_monotonic = (
                    time.monotonic() + SESSION_RECHECK_AFTER_SECONDS
                )
                sleep_for = SESSION_RECHECK_AFTER_SECONDS
            except Exception as e:  # noqa: BLE001 — engine never crashes on per-iteration error
                self.emit(
                    "engine_error",
                    level="error",
                    message=f"{type(e).__name__}: {e}",
                )
                sleep_for = 15.0

            self.stop_event.wait(sleep_for)

        self.emit("engine_stopped", level="info")

    # ---------- pause helpers ----------

    def _engine_paused(self, now: float) -> bool:
        return self.engine_paused_until_monotonic > now

    def _pause_remaining(self, now: float) -> float:
        return max(0.0, self.engine_paused_until_monotonic - now)

    def _maybe_pause_for_rate_limit(self) -> None:
        if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            until = time.monotonic() + RATE_LIMIT_PAUSE_SECONDS
            self.engine_paused_until_monotonic = max(
                self.engine_paused_until_monotonic, until
            )
            self.emit(
                "rate_limit_pause",
                level="warning",
                message=(
                    f"{self.consecutive_failures} consecutive failures — "
                    f"pausing engine for {RATE_LIMIT_PAUSE_SECONDS // 60} min"
                ),
            )
            self.consecutive_failures = 0

    # ---------- polling cadence ----------

    def _poll_new_leads_due(self, now: float) -> bool:
        # Always poll on the first tick. ``time.monotonic()``'s reference point is
        # platform-defined: on some platforms it starts near 0 at process start,
        # so ``(now - 0.0) >= interval`` would otherwise delay the very first
        # new-lead poll by a full interval. Mirrors _poll_replies_due.
        if self.last_new_leads_poll == 0.0:
            return True
        interval = self.config.poll_interval_minutes * 60
        return (now - self.last_new_leads_poll) >= interval

    # Floor between reply due-checks. Per-lead ``next_check_at`` now governs
    # *which* leads are actually contacted; the old global
    # ``reply_check_interval_minutes`` gate (3 min) would mask the 2-min engaged
    # cadence, so we relax to a short floor and let _do_poll_replies cheaply
    # return early when nothing is due or during quiet hours. The adaptive sleep
    # (5s active / 15s idle) already paces the loop.
    REPLY_POLL_FLOOR_SECONDS = 5.0

    def _poll_replies_due(self, now: float) -> bool:
        if self.last_replies_poll == 0.0:
            return True
        return (now - self.last_replies_poll) >= self.REPLY_POLL_FLOOR_SECONDS

    def _adaptive_sleep_seconds(self) -> float:
        active = conversation.get_active_phones()
        pending = bool(self.pending_retries)
        return 5.0 if (active or pending) else 15.0

    # ---------- new-lead flow ----------

    def _do_poll_new_leads(self) -> None:
        try:
            leads = providers.sheet.get_new_leads()
        except SheetAuthRequiredError as e:
            # Surface the remediation string alongside the message — this is
            # the one error type where the exception carries actionable
            # operator instructions ("Run `python -m tools.connect_sheets`…")
            # that the operator needs to act on.
            self.emit(
                "poll_leads_error",
                level="error",
                message=str(e),
                remediation=getattr(e, "remediation", ""),
            )
            # Drop the cached worksheet so the next poll re-reads
            # credentials/user_token.json from disk. If the coordinator
            # re-runs tools.connect_sheets in the meantime, the engine
            # recovers without restart.
            providers.sheet.reset_client()
            return
        except Exception as e:  # noqa: BLE001
            self.emit("poll_leads_error", level="error", message=str(e))
            return
        for lead in leads:
            if self.stop_event.is_set():
                return
            self._handle_new_lead(lead)

    def _handle_new_lead(self, lead: Any) -> None:
        lead_dict = lead.to_dict() if hasattr(lead, "to_dict") else dict(lead)
        phone = lead_dict.get("phone", "")
        if not phone:
            self.emit(
                "new_lead_skipped",
                level="warning",
                message="lead has no phone — ignored",
            )
            return

        self.emit(
            "new_lead_detected",
            level="info",
            phone=phone,
            message=(
                f"{lead_dict.get('full_name', '(unknown)')} • "
                f"{lead_dict.get('program', '?')}"
            ),
        )

        try:
            cs = conversation.add_lead(lead_dict, max_turns=self.config.max_turns)
        except Exception as e:  # noqa: BLE001
            self.emit("state_error", level="error", phone=phone, message=str(e))
            return

        text = self._format_initial_message(cs)
        self._try_send(phone=phone, text=text, kind="initial", lead=lead_dict)

    def _format_initial_message(self, cs: Any) -> str:
        template = self.config.initial_message
        try:
            return template.format(
                name=cs.lead_name or "there",
                program=cs.program_interest or "an Art of Living program",
            )
        except KeyError as e:
            self.emit(
                "template_error",
                level="warning",
                message=f"initial_message missing placeholder {e}; using as-is",
            )
            return template

    def _seed_engagement_schedule(self, phone: str) -> None:
        """After a successful opener, seed the await_first poll schedule.

        The opener itself is sent immediately and is NOT subject to quiet
        hours — only reply-responses are. Here we just record the send time
        as the anchor and compute the first due-check time.
        """
        from modules import engagement_schedule as es

        now = datetime.now(timezone.utc)
        first_check = es.next_check_at(es.PHASE_AWAIT_FIRST, now, now)
        if first_check is None:
            self.emit(
                "schedule_seed_warning",
                level="warning",
                phone=phone,
                message="await_first seeding got a None next_check_at",
            )
        conversation.set_schedule(
            phone,
            phase=es.PHASE_AWAIT_FIRST,
            initial_sent_at=now.isoformat(),
            next_check_at=first_check.isoformat() if first_check else None,
        )

    # ---------- reply flow ----------

    def _do_poll_replies(self) -> None:
        from modules import engagement_schedule as es

        now = datetime.now(timezone.utc)
        if es.in_quiet_hours(now):
            return  # no detection/response during quiet hours; resumes at 08:00 IST
        state = conversation.load_state()

        def _is_due(cs: Any) -> bool:
            # One bad/legacy ``next_check_at`` must not crash the whole batch:
            # parse defensively and skip this lead (warn) on failure so the
            # other due leads are still processed.
            if cs.status != conversation.STATUS_ENGAGED or cs.next_check_at is None:
                return False
            try:
                return _parse_iso_utc(cs.next_check_at) <= now
            except (TypeError, ValueError) as e:
                self.emit(
                    "schedule_parse_error",
                    level="warning",
                    phone=cs.lead_phone,
                    message=f"unparseable next_check_at {cs.next_check_at!r}: {e}",
                )
                return False

        due = [cs.lead_phone for cs in state.values() if _is_due(cs)]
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
                self._advance_or_expire(phone, state.get(phone))
            else:
                self._handle_lead_reply(phone, reply)

    def _handle_lead_reply(self, phone: str, reply_text: str) -> None:
        try:
            cs = conversation.add_turn(phone, "lead", reply_text)
        except Exception as e:  # noqa: BLE001
            self.emit("state_error", level="error", phone=phone, message=str(e))
            return

        self.emit(
            "lead_replied",
            level="info",
            phone=phone,
            message=reply_text[:120],
        )

        # If the lead's reply is a clear closing signal ("ok", "thanks",
        # "bye", "got it", etc.), close the conversation silently — no need
        # to send a goodbye message back. The last AI/templated turn was
        # already the natural end of the exchange.
        # NOTE: detection is English-only by design — Hindi/Hinglish closings
        # ("theek hai", "ठीक है") deliberately fall through to the LLM. See
        # _CLOSING_TOKENS and _is_closing_statement().
        if _is_closing_statement(reply_text):
            self.emit(
                "lead_closed_conversation",
                level="info",
                phone=phone,
                message=f"closing signal detected: {reply_text[:60]!r} — skipping AI reply",
            )
            self._close(phone)
            return

        # Detect language on first reply if config asks for auto, then cache.
        if self.config.language == "auto" and not cs.detected_language:
            try:
                lang = ai_responder.detect_language(reply_text)
                conversation.set_detected_language(phone, lang)
                self.emit(
                    "language_detected",
                    level="debug",
                    phone=phone,
                    message=lang,
                )
            except Exception as e:  # noqa: BLE001
                self.emit(
                    "language_detect_error",
                    level="warning",
                    phone=phone,
                    message=str(e),
                )

        # Reload state — detect_language may have written.
        state = conversation.load_state()
        cs = state.get(phone)
        if cs is None:
            return

        # Already at max turns? Skip generation; go straight to handoff.
        if conversation.is_maxed_out(phone):
            self._send_handoff(cs)
            return

        # Generate AI response.
        turns_remaining = max(0, cs.max_turns - cs.turn_count)
        try:
            response_text = ai_responder.generate_response(
                lead=cs,
                history=cs.history,
                turns_remaining=turns_remaining,
                config=self.config,
            )
        except GenerationError as e:
            self.emit(
                "ai_response_failed",
                level="error",
                phone=phone,
                message=str(e),
            )
            return

        sent = self._try_send(
            phone=phone, text=response_text, kind="response", lead=None
        )
        if not sent:
            return  # error/retry path already handled

        # The reply-RESPONSE was sent (and recorded by _try_send). Re-anchor the
        # per-lead schedule to the engaged cadence (2-min windows) and classify
        # the exchange to decide whether to keep going, resolve, or hand off.
        from modules import engagement_schedule as es

        now = datetime.now(timezone.utc)
        nxt = es.next_check_at(es.PHASE_ENGAGED, now, now)
        conversation.set_schedule(
            phone,
            phase=es.PHASE_ENGAGED,
            last_response_at=now.isoformat(),
            next_check_at=nxt.isoformat() if nxt else None,
        )
        cs = conversation.bump_reply_turns(phone)
        try:
            verdict = ai_responder.classify_conversation(self._history_dicts(cs))
        except Exception as e:  # noqa: BLE001 — a flaky classify must not abort the poll
            # Containment: a rate-limit / network / malformed-response failure here
            # must not crash _do_poll_replies for every other lead. Default to
            # keeping the lead ENGAGED (treat as continue) so it is never wrongly
            # closed; the engaged next_check_at set just above keeps it pollable and
            # it recovers on the next scheduled check.
            self.emit("classify_error", level="warning", phone=phone, message=str(e))
            verdict = ai_responder.CONTINUE
        if verdict == ai_responder.RESOLVED:
            self._close(phone)
            return
        if verdict == ai_responder.NEEDS_HUMAN:
            self._close(phone, needs_human=True)
            return
        if cs.reply_turns >= 3:
            self._close(phone, needs_human=True)
            return
        # else: stay engaged; next_check_at drives the 2-min window.

        # Safety bound: if the existing turn budget is also exhausted, fall back
        # to the legacy handoff. In practice the reply_turns>=3 cap above closes
        # first (3 reply-responses < default max_turns=5), so this rarely fires.
        if conversation.is_maxed_out(phone):
            cs = conversation.load_state().get(phone)
            if cs is not None:
                self._send_handoff(cs)

    # ---------- handoff ----------

    def _send_handoff(self, cs: Any) -> None:
        # When handoff_message is empty, skip the WhatsApp send entirely —
        # the last AI-generated message is the natural close. Still update
        # state and write the Sheet so the conversation is properly closed.
        handoff_text = (self.config.handoff_message or "").strip()
        if not handoff_text:
            try:
                final = conversation.close_conversation(
                    cs.lead_phone, status=conversation.STATUS_HANDED_OFF
                )
            except Exception as e:  # noqa: BLE001
                self.emit(
                    "state_error",
                    level="error",
                    phone=cs.lead_phone,
                    message=str(e),
                )
                return
            self._write_close_to_sheet(final)
            self.emit(
                "conversation_closed",
                level="info",
                phone=cs.lead_phone,
                message=f"closed after {final.turn_count} turns (no handoff template)",
            )
            return

        sent = self._try_send(
            phone=cs.lead_phone,
            text=handoff_text,
            kind="handoff",
            lead=None,
        )
        if not sent:
            return
        try:
            final = conversation.close_conversation(
                cs.lead_phone, status=conversation.STATUS_HANDED_OFF
            )
        except Exception as e:  # noqa: BLE001
            self.emit(
                "state_error", level="error", phone=cs.lead_phone, message=str(e)
            )
            return
        self._write_close_to_sheet(final)
        self.emit(
            "conversation_closed",
            level="info",
            phone=cs.lead_phone,
            message=f"handed off after {final.turn_count} turns",
        )

    # ---------- engagement due-check helpers ----------

    def _advance_or_expire(self, phone: str, cs: Any) -> None:
        """No reply at this due-check: roll the schedule forward or expire.

        Picks the right anchor for the lead's current phase, computes the next
        scheduled check, and either re-arms ``next_check_at`` or — when the
        schedule is exhausted with no reply ever received — closes the
        conversation and flags it for a human.

        ``cs`` is the conversation state already loaded by ``_do_poll_replies``
        for this poll cycle; we avoid a redundant ``load_state()`` here.
        """
        from modules import engagement_schedule as es

        if cs is None:
            return
        anchor_iso = (
            cs.last_response_at
            if cs.phase == es.PHASE_ENGAGED
            else cs.initial_sent_at
        )
        if anchor_iso is None:
            return
        nxt = es.next_check_at(
            cs.phase,
            _parse_iso_utc(anchor_iso),
            datetime.now(timezone.utc),
        )
        if nxt is None:
            self._close(phone, needs_human=True)  # no reply within the schedule
        else:
            conversation.set_schedule(phone, next_check_at=nxt.isoformat())

    def _close(self, phone: str, needs_human: bool = False) -> None:
        """Close a conversation as handed_off; optionally flag for a human.

        Reuses the existing close + Sheet-write path. When ``needs_human`` is
        set, also raises the Sheet's needs-human flag so a coordinator picks the
        lead up. Emits a single ``conversation_closed`` event recording whether
        the human flag was set.

        Idempotent: a second call on an already-closed/handed-off/failed phone
        is a no-op, so we never emit a duplicate ``conversation_closed`` event.
        """
        existing = conversation.load_state().get(phone)
        if existing is not None and existing.status in conversation.CLOSED_STATUSES:
            return
        try:
            final = conversation.close_conversation(
                phone, status=conversation.STATUS_HANDED_OFF
            )
        except Exception as e:  # noqa: BLE001
            self.emit("state_error", level="error", phone=phone, message=str(e))
            return
        self._write_close_to_sheet(final)
        if needs_human:
            try:
                providers.sheet.flag_needs_human(final.sheet_row_id)
            except Exception as e:  # noqa: BLE001
                self.emit(
                    "sheet_write_error",
                    level="warning",
                    phone=phone,
                    message=f"flag_needs_human failed: {e}",
                )
        self.emit(
            "conversation_closed",
            level="info",
            phone=phone,
            needs_human=needs_human,
            message=(
                f"closed after {final.turn_count} turns"
                + (" (flagged for human)" if needs_human else "")
            ),
        )

    @staticmethod
    def _history_dicts(cs: Any) -> list[dict]:
        """Conversation history as ``[{"role":.., "text":..}, ...]``.

        Matches the key names ``classify_conversation`` / ``generate_response``
        read from each turn. Strips the per-turn ``timestamp`` that state stores.
        """
        return [
            {"role": t.get("role", ""), "text": t.get("text", "")}
            for t in (cs.history or [])
        ]

    # ---------- send + retry plumbing ----------

    def _try_send(
        self,
        *,
        phone: str,
        text: str,
        kind: str,
        lead: dict | None,
    ) -> bool:
        """Single send attempt. Returns ``True`` on success.

        ``kind`` controls which event fires on success
        (``initial_sent`` / ``ai_response_sent`` / ``handoff_sent``) and which
        post-send actions run (Sheet ``engaged`` write for ``initial``).
        """
        try:
            providers.whatsapp.send_message(phone, text)
        except WhatsAppSessionError:
            raise
        except WhatsAppSendError as e:
            self._on_send_failed(
                phone=phone,
                kind=kind,
                reason=e.reason,
                text=text,
                lead=lead,
                error_msg=str(e),
            )
            return False
        except Exception as e:  # noqa: BLE001
            self.emit(
                "send_error",
                level="error",
                phone=phone,
                message=f"{type(e).__name__}: {e}",
            )
            self.consecutive_failures += 1
            self._maybe_pause_for_rate_limit()
            return False

        # Success path.
        self.consecutive_failures = 0
        try:
            cs = conversation.add_turn(phone, "coordinator", text)
            if kind == "initial":
                self._mark_engaged_in_sheet(cs)
                self._seed_engagement_schedule(phone)
        except Exception as e:  # noqa: BLE001
            self.emit("state_error", level="error", phone=phone, message=str(e))

        event_type = {
            "initial": "initial_sent",
            "response": "ai_response_sent",
            "handoff": "handoff_sent",
        }.get(kind, "message_sent")
        self.emit(event_type, level="info", phone=phone, message=text[:120])
        return True

    def _on_send_failed(
        self,
        *,
        phone: str,
        kind: str,
        reason: str,
        text: str,  # noqa: ARG002 — held for future replay-on-retry
        lead: dict | None,
        error_msg: str,
    ) -> None:
        # Permanent failures: no retry; mark failed and move on.
        if reason in PERMANENT_FAILURES:
            self.consecutive_failures += 1
            self.emit(
                "send_failed",
                level="error",
                phone=phone,
                failure_reason=reason,
                message=error_msg,
            )
            self._finalize_failed(phone, reason)
            self._maybe_pause_for_rate_limit()
            return

        # Transient: if this WAS the retry, give up; otherwise schedule a retry.
        if reason in TRANSIENT_FAILURES:
            existing = self.pending_retries.get(phone)
            if existing is not None and existing.kind == kind:
                # Retry attempt failed too — mark failed for real.
                self.consecutive_failures += 1
                self.pending_retries.pop(phone, None)
                self.emit(
                    "send_failed",
                    level="error",
                    phone=phone,
                    failure_reason=reason,
                    attempt=existing.attempt + 1,
                    message=f"failed after retry: {error_msg}",
                )
                self._finalize_failed(phone, reason)
                self._maybe_pause_for_rate_limit()
                return

            # First failure: schedule one retry.
            self.pending_retries[phone] = PendingRetry(
                phone=phone,
                kind=kind,
                lead=lead or {},
                retry_at=time.monotonic() + TRANSIENT_RETRY_DELAY_SECONDS,
                attempt=1,
            )
            self.emit(
                "send_retry_scheduled",
                level="warning",
                phone=phone,
                failure_reason=reason,
                attempt=1,
                message=(
                    f"will retry in {TRANSIENT_RETRY_DELAY_SECONDS}s: {error_msg}"
                ),
            )
            return

        # Unknown reason — treat as permanent for safety.
        self.consecutive_failures += 1
        self.emit(
            "send_failed",
            level="error",
            phone=phone,
            failure_reason=reason,
            message=f"unknown reason: {error_msg}",
        )
        self._finalize_failed(phone, reason)
        self._maybe_pause_for_rate_limit()

    def _finalize_failed(self, phone: str, reason: str) -> None:
        """Mark lead failed in state + Sheet."""
        try:
            cs = conversation.mark_failed(phone, reason)
        except Exception as e:  # noqa: BLE001
            self.emit("state_error", level="error", phone=phone, message=str(e))
            return
        self._write_close_to_sheet(cs, failure_reason=reason)

    def _process_pending_retries(self, now: float) -> None:
        if not self.pending_retries:
            return
        due_phones = [
            p for p, pr in self.pending_retries.items() if pr.retry_at <= now
        ]
        for phone in due_phones:
            pr = self.pending_retries[phone]
            self.emit(
                "send_retry_attempt",
                level="info",
                phone=phone,
                attempt=pr.attempt,
            )

            cs = conversation.load_state().get(phone)
            if cs is None:
                # State lost; abandon retry.
                self.pending_retries.pop(phone, None)
                continue

            if pr.kind == "initial":
                text = self._format_initial_message(cs)
                sent = self._try_send(
                    phone=phone, text=text, kind="initial", lead=pr.lead
                )
            elif pr.kind == "response":
                turns_remaining = max(0, cs.max_turns - cs.turn_count)
                try:
                    text = ai_responder.generate_response(
                        lead=cs,
                        history=cs.history,
                        turns_remaining=turns_remaining,
                        config=self.config,
                    )
                except GenerationError as e:
                    self.emit(
                        "ai_response_failed",
                        level="error",
                        phone=phone,
                        message=str(e),
                    )
                    self.pending_retries.pop(phone, None)
                    continue
                sent = self._try_send(
                    phone=phone, text=text, kind="response", lead=None
                )
            elif pr.kind == "handoff":
                sent = self._try_send(
                    phone=phone,
                    text=self.config.handoff_message,
                    kind="handoff",
                    lead=None,
                )
                if sent:
                    try:
                        cs_after = conversation.close_conversation(phone)
                        self._write_close_to_sheet(cs_after)
                    except Exception as e:  # noqa: BLE001
                        self.emit(
                            "state_error",
                            level="error",
                            phone=phone,
                            message=str(e),
                        )
            else:
                self.pending_retries.pop(phone, None)
                continue

            if sent:
                self.pending_retries.pop(phone, None)
                self.emit(
                    "send_succeeded_on_retry",
                    level="info",
                    phone=phone,
                    attempt=pr.attempt,
                )

    # ---------- Sheet sync ----------

    def _mark_engaged_in_sheet(self, cs: Any) -> None:
        try:
            providers.sheet.mark_engager_status(
                cs.sheet_row_id,
                "engaged",
            )
        except Exception as e:  # noqa: BLE001
            self.emit(
                "sheet_write_error",
                level="warning",
                phone=cs.lead_phone,
                message=str(e),
            )

    def _write_close_to_sheet(
        self, cs: Any, failure_reason: str | None = None
    ) -> None:
        if cs is None:
            return
        try:
            status = (
                cs.status
                if cs.status in ("handed_off", "failed")
                else "failed"
            )
            providers.sheet.mark_engager_status(
                cs.sheet_row_id,
                status,
                failure_reason=failure_reason,
            )
            providers.sheet.write_conversation_log(
                cs.sheet_row_id,
                conversation.summarize(cs),
            )
        except Exception as e:  # noqa: BLE001
            self.emit(
                "sheet_write_error",
                level="warning",
                phone=cs.lead_phone,
                message=str(e),
            )

    # ---------- browser idle ----------

    def _maybe_close_idle_browser(self) -> None:
        try:
            providers.whatsapp.maybe_close_idle(
                self.config.browser_idle_timeout_minutes
            )
        except Exception as e:  # noqa: BLE001
            self.emit(
                "browser_idle_close_error", level="debug", message=str(e)
            )


# ---------- entry points ----------

def run_engine(stop_event: threading.Event | None = None) -> None:
    """Library entry point — used by the Streamlit dashboard's Start button."""
    Engine(stop_event=stop_event).run()


def _setup_signal_handlers(stop_event: threading.Event) -> None:
    def handler(signum: int, frame: Any) -> None:  # noqa: ARG001
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            # Not the main thread, or signal unsupported on this platform.
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "AoL Lead Engager — autonomous WhatsApp lead-engagement loop. "
            "Reads new leads from a Google Sheet (or demo mock) and runs "
            "multi-turn AI conversations via WhatsApp Web."
        )
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help=(
            "Run a single iteration of new-lead and reply polling, then exit. "
            "Useful as a smoke test."
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=os.getenv("ENGINE_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s: %(message)s",
    )

    stop = threading.Event()
    _setup_signal_handlers(stop)

    eng = Engine(stop_event=stop)

    if args.once:
        eng.emit(
            "engine_started",
            level="info",
            message=f"DEMO_MODE={eng.demo_mode} (single-iteration smoke test)",
        )
        eng.maybe_run_housekeeper()
        try:
            eng._do_poll_new_leads()
            eng._do_poll_replies()
            eng._process_pending_retries(time.monotonic())
        except WhatsAppSessionError as e:
            eng.emit("session_expired", level="error", message=str(e))
        eng.emit(
            "engine_smoke_test_complete",
            level="info",
            message="single iteration done; exiting",
        )
        return 0

    eng.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
