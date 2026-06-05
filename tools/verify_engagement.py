"""Offline checks for the engagement loop. Run: python -m tools.verify_engagement"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from modules import engagement_schedule as es

IST = es.IST


def check_await_first_progression() -> bool:
    t0 = datetime(2026, 6, 4, 6, 0, tzinfo=timezone.utc)  # 11:30 IST
    # just after t0 -> first check at +5m
    nxt = es.next_check_at(es.PHASE_AWAIT_FIRST, t0, t0 + timedelta(seconds=1))
    assert nxt == t0 + timedelta(minutes=5), nxt
    # after 32m -> next is the +60m (30-min cadence) boundary
    nxt = es.next_check_at(es.PHASE_AWAIT_FIRST, t0, t0 + timedelta(minutes=32))
    assert nxt == t0 + timedelta(minutes=60), nxt
    # after the final 390m check -> exhausted
    assert es.next_check_at(es.PHASE_AWAIT_FIRST, t0, t0 + timedelta(minutes=400)) is None
    return True


def check_engaged_window() -> bool:
    t0 = datetime(2026, 6, 4, 6, 0, tzinfo=timezone.utc)
    nxt = es.next_check_at(es.PHASE_ENGAGED, t0, t0 + timedelta(seconds=1))
    assert nxt == t0 + timedelta(minutes=2), nxt
    assert es.next_check_at(es.PHASE_ENGAGED, t0, t0 + timedelta(minutes=31)) is None
    return True


def check_quiet_hours_shift() -> bool:
    # 23:30 IST -> next day 08:00 IST
    late = datetime(2026, 6, 4, 23, 30, tzinfo=IST)
    shifted = es.apply_quiet_hours(late)
    assert shifted.astimezone(IST).hour == 8 and shifted.astimezone(IST).day == 5, shifted
    # 06:00 IST -> same day 08:00 IST
    early = datetime(2026, 6, 4, 6, 0, tzinfo=IST)
    assert es.apply_quiet_hours(early).astimezone(IST).hour == 8
    # 14:00 IST -> unchanged
    noon = datetime(2026, 6, 4, 14, 0, tzinfo=IST)
    assert es.apply_quiet_hours(noon) == noon
    return True


def check_interval_scale() -> bool:
    import os
    os.environ["ENGAGE_INTERVAL_SCALE"] = "0.001"
    try:
        t0 = datetime(2026, 6, 4, 6, 0, tzinfo=timezone.utc)
        nxt = es.next_check_at(es.PHASE_ENGAGED, t0, t0 + timedelta(milliseconds=1))
        # 2 logical min * 0.001
        assert nxt == t0 + timedelta(minutes=2 * 0.001), nxt
    finally:
        del os.environ["ENGAGE_INTERVAL_SCALE"]
    return True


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


def check_state_schedule_roundtrip() -> bool:
    from modules.conversation import ConversationState
    cs = ConversationState(
        lead_phone="+91", lead_name="Test", program_interest="SKY",
        phase="engaged", reply_turns=2,
        next_check_at="2026-06-04T06:00:00+00:00",
    )
    again = ConversationState.from_dict(cs.to_dict())
    assert again.phase == "engaged" and again.reply_turns == 2
    assert again.next_check_at == "2026-06-04T06:00:00+00:00"
    # old state file with none of the new keys still loads with defaults
    legacy = ConversationState.from_dict(
        {"lead_phone": "+92", "lead_name": "", "program_interest": ""}
    )
    assert legacy.phase == "await_first" and legacy.reply_turns == 0
    assert legacy.initial_sent_at is None and legacy.next_check_at is None
    return True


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


def check_clean_message_text() -> bool:
    from modules import whatsapp as wa
    # data-pre-plain-text inner_text is already clean
    assert wa._clean_message_text("Does 9 pm work tomorrow") == "Does 9 pm work tomorrow"
    # whole-bubble fallback: newline + trailing 24h timestamp stripped
    assert wa._clean_message_text("Does 9 pm work tomorrow\n21:09") == "Does 9 pm work tomorrow"
    # 12h am/pm timestamp stripped
    assert wa._clean_message_text("Hey 9:09 PM") == "Hey"
    # a time-like phrase NOT at the end is preserved
    assert wa._clean_message_text("call at 9:00 please") == "call at 9:00 please"
    assert wa._clean_message_text("") == ""
    return True


def check_known_facts_in_context() -> bool:
    from types import SimpleNamespace
    from modules import ai_responder as ar

    cfg = SimpleNamespace(
        active_prompt_version="v8", tone="reserved",
        known_facts={
            "calling_window": "evenings 6-8 PM",
            "programs": {"Happiness Program": {
                "format": "online", "description": "", "eligibility": "anyone 18+"}},
            "default": {},
        },
    )
    # Distinctive marker of the INJECTED section (the persona text also mentions
    # "[KNOWN FACTS]", so we key off the injected header's em-dash prefix).
    HDR = "[KNOWN FACTS —"
    lead = {"lead_name": "", "program_interest": "Happiness Program"}
    ctx = ar.build_context(lead, [], 3, cfg)
    assert HDR in ctx, "facts section missing"
    assert "Our team calls during: evenings 6-8 PM" in ctx, ctx
    assert "Format: online" in ctx and "Who can join: anyone 18+" in ctx, ctx
    assert "What this program is:" not in ctx, "empty description should be omitted"

    # No facts configured -> no injected section at all.
    cfg2 = SimpleNamespace(active_prompt_version="v8", tone="reserved", known_facts={})
    ctx2 = ar.build_context({"program_interest": "X"}, [], 3, cfg2)
    assert HDR not in ctx2, "section should be absent when no facts set"

    # Unknown program falls back to `default`.
    cfg3 = SimpleNamespace(active_prompt_version="v8", tone="reserved",
                           known_facts={"default": {"format": "both"}})
    ctx3 = ar.build_context({"program_interest": "Mystery"}, [], 3, cfg3)
    assert HDR in ctx3 and "Format: both" in ctx3, ctx3
    return True


CHECKS = [
    ("await_first progression", check_await_first_progression),
    ("engaged window + expiry", check_engaged_window),
    ("quiet-hours shift", check_quiet_hours_shift),
    ("interval scale env", check_interval_scale),
    ("_decide_new_reply dedup", check_decide_new_reply),
    ("state schedule roundtrip", check_state_schedule_roundtrip),
    ("classify_conversation mapping", check_classify_mapping),
    ("_clean_message_text", check_clean_message_text),
    ("known_facts in context", check_known_facts_in_context),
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
