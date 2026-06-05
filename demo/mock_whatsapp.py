"""Demo-mode mock for the WhatsApp I/O layer.

:func:`send_message` simulates a 1-second send latency, logs the (phone, text)
pair, and returns ``True``. :func:`scrape_new_replies` drips scripted replies
from ``demo/synthetic_replies.json`` — at most one new reply per phone per
call, gated by ``REPLY_DELAY_SECONDS``, so the engine experiences "they
replied" as an event that arrives several polls later rather than instantly.

API surface matches :mod:`modules.whatsapp` so :mod:`providers` can swap
between them based on ``DEMO_MODE``.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

REPLIES_PATH = Path("demo/synthetic_replies.json")

# Seconds between successive replies for the same phone — controls drip speed.
REPLY_DELAY_SECONDS = 30

_lock = threading.Lock()
_state: dict[str, Any] = {
    "scripts": None,  # phone -> list[str], lazy-loaded
    "indices": {},  # phone -> next reply index
    "next_available_at": {},  # phone -> monotonic time when next reply unlocks
    "sent": [],  # list of (phone, text)
}


def _ensure_loaded() -> None:
    with _lock:
        if _state["scripts"] is not None:
            return
        if REPLIES_PATH.exists():
            with REPLIES_PATH.open() as f:
                _state["scripts"] = json.load(f)
        else:
            _state["scripts"] = {}


def send_message(phone: str, text: str) -> bool:
    """Pretend to send; sleep 1s; log; return True."""
    _ensure_loaded()
    time.sleep(1)
    with _lock:
        _state["sent"].append((phone, text))
        # Arm the reply drip-timer once the first message goes out.
        if phone not in _state["next_available_at"]:
            _state["next_available_at"][phone] = time.monotonic() + REPLY_DELAY_SECONDS
    return True


def scrape_new_replies(active_phones: list[str]) -> dict[str, str | None]:
    """Return next scripted reply per phone, gated by REPLY_DELAY_SECONDS."""
    _ensure_loaded()
    out: dict[str, str | None] = {}
    now = time.monotonic()
    with _lock:
        for phone in active_phones:
            available_at = _state["next_available_at"].get(phone)
            if available_at is None or now < available_at:
                out[phone] = None
                continue
            script = _state["scripts"].get(phone, [])
            idx = _state["indices"].get(phone, 0)
            if idx >= len(script):
                out[phone] = None
                continue
            reply = script[idx]
            _state["indices"][phone] = idx + 1
            # Arm next reply window.
            _state["next_available_at"][phone] = now + REPLY_DELAY_SECONDS
            out[phone] = reply
    return out


def maybe_close_idle(idle_minutes: int) -> bool:  # noqa: ARG001
    """No-op in demo mode — there's no browser to close."""
    return False


def close_browser() -> None:
    """No-op in demo mode."""
    return


def get_sent() -> list[tuple[str, str]]:
    """Inspection helper — (phone, text) pairs sent so far."""
    with _lock:
        return list(_state["sent"])


def reset() -> None:
    """Reset state — useful for tests and demo re-runs."""
    with _lock:
        _state["scripts"] = None
        _state["indices"].clear()
        _state["next_available_at"].clear()
        _state["sent"].clear()
