"""WhatsApp Web automation via Playwright.

Loaded only in real mode. Playwright is imported **lazily inside functions** so
demo-mode users never need the package installed; if the engine is in real
mode and Playwright is missing, a structured :class:`WhatsAppSessionError`
surfaces with the exact install command — no raw ``ImportError`` traceback
reaches the operator.

Session persistence
-------------------
Uses ``launch_persistent_context`` with a ``user_data_dir`` (``CHROME_PROFILE_PATH``
env var; default ``~/.aol-coordinator-chrome``). The coordinator scans the QR
code **once** on first launch; the session persists indefinitely across engine
restarts. WhatsApp Web sessions typically survive 30+ days idle.

Failure detection
-----------------
Maps WhatsApp Web failure surfaces to :class:`WhatsAppSendError` ``reason``
codes per the resilience taxonomy:

- ``invalid_phone`` — DOM dialog "Phone number shared via URL is invalid"
- ``not_on_whatsapp`` — DOM warning "Phone number not on WhatsApp"
- ``network_timeout`` — Playwright TimeoutError during navigation
- ``send_confirmation_missing`` — outbound bubble checkmark not seen in 15s
- ``dom_changed`` — expected selector not found (WhatsApp UI changed)

Engine-level :class:`WhatsAppSessionError` fires on: QR code re-appeared
(session expired), Playwright not installed, browser failed to launch.

Browser lifecycle
-----------------
**Lazy launch** on first :func:`send_message` (not on engine start). **Auto-close**
after ``browser_idle_timeout_minutes`` of inactivity (engine drives via
:func:`maybe_close_idle`). **Auto-relaunch** if the Playwright process exited
unexpectedly between sends.
"""
from __future__ import annotations

import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from modules.exceptions import WhatsAppSendError, WhatsAppSessionError

WA_WEB_URL = "https://web.whatsapp.com"

# Selectors — kept aria-label / data-testid-based for DOM-resilience.
QR_SELECTOR = "canvas[aria-label*='Scan' i]"
CHAT_LIST_SELECTOR = "[aria-label='Chat list']"
MESSAGE_INPUT_SELECTOR = "div[role='textbox'][contenteditable='true']"
SEND_CONFIRMATION_SELECTORS = (
    "[aria-label*='Message sent']",
    "[aria-label*='Delivered']",
    "[data-icon='msg-check']",
)

# Module-level browser state — guarded by _browser_lock.
_browser_lock = threading.Lock()
_browser_state: dict[str, Any] = {
    "playwright": None,
    "context": None,
    "page": None,
    "last_activity": 0.0,
}

# phone -> last incoming-message text we already surfaced to the engine
_last_seen_incoming: dict[str, str] = {}


def _decide_new_reply(phone: str, last_bubble_text: str | None,
                      last_bubble_incoming: bool) -> str | None:
    """Return the reply text if the chat's last bubble is a NEW incoming
    message, else None. Dedup is by text vs the last reply surfaced for `phone`.
    Pure -- no I/O. Caller updates _last_seen_incoming on a non-None return."""
    if not last_bubble_incoming or not last_bubble_text:
        return None
    if _last_seen_incoming.get(phone) == last_bubble_text:
        return None
    return last_bubble_text


def _profile_dir() -> Path:
    """Return the persistent Chrome profile directory."""
    raw = os.getenv("CHROME_PROFILE_PATH", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".aol-coordinator-chrome"


def _has_chrome() -> bool:
    """Best-effort check for a real Chrome install; otherwise use bundled Chromium."""
    candidates = (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    )
    return any(Path(p).exists() for p in candidates)


def _import_playwright() -> tuple[Any, Any]:
    """Lazy-import sync_playwright and TimeoutError."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise WhatsAppSessionError(
            "Playwright is required for real-mode WhatsApp but is not installed.\n"
            "Fix: pip install playwright && playwright install chromium\n"
            "Or set DEMO_MODE=true in .env to run with mocks."
        ) from e
    return sync_playwright, PlaywrightTimeout


def _close_unlocked() -> None:
    """Tear down browser state. Caller must hold ``_browser_lock``."""
    for key in ("page", "context"):
        obj = _browser_state.get(key)
        if obj is not None:
            try:
                obj.close()
            except Exception:
                pass
        _browser_state[key] = None
    pw = _browser_state.get("playwright")
    if pw is not None:
        try:
            pw.stop()
        except Exception:
            pass
    _browser_state["playwright"] = None
    _browser_state["last_activity"] = 0.0
    _last_seen_incoming.clear()


def _ensure_browser() -> Any:
    """Launch (or relaunch) Playwright Chromium in persistent context.

    Returns the active page object. Raises :class:`WhatsAppSessionError` if
    Playwright isn't installed, the browser fails to launch, or the QR code is
    showing (session needs login).
    """
    sync_playwright, PlaywrightTimeout = _import_playwright()

    with _browser_lock:
        page = _browser_state.get("page")
        # Reuse if still alive
        if page is not None:
            try:
                _ = page.title()  # cheap liveness probe
                _browser_state["last_activity"] = time.monotonic()
                return page
            except Exception:
                _close_unlocked()

        # Launch fresh
        pw = sync_playwright().start()
        try:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(_profile_dir()),
                headless=False,
                channel="chrome" if _has_chrome() else None,
            )
        except Exception as e:
            try:
                pw.stop()
            except Exception:
                pass
            raise WhatsAppSessionError(
                f"Failed to launch Chromium: {e}. "
                "Run 'playwright install chromium' if you haven't already."
            ) from e

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(WA_WEB_URL, timeout=30_000)
        except PlaywrightTimeout as e:
            try:
                ctx.close()
                pw.stop()
            except Exception:
                pass
            raise WhatsAppSessionError(f"Could not load WhatsApp Web: {e}") from e

        # Wait briefly for either QR or chat list to appear
        try:
            page.wait_for_selector(
                f"{QR_SELECTOR}, {CHAT_LIST_SELECTOR}", timeout=20_000
            )
        except PlaywrightTimeout:
            pass  # fall through to QR check

        if page.locator(QR_SELECTOR).count() > 0:
            raise WhatsAppSessionError(
                "WhatsApp Web session expired — please scan QR code to reconnect. "
                "The browser window is open; on your phone go to "
                "Settings → Linked Devices → Link a Device and scan the code."
            )

        _browser_state["playwright"] = pw
        _browser_state["context"] = ctx
        _browser_state["page"] = page
        _browser_state["last_activity"] = time.monotonic()
        return page


def send_message(phone: str, text: str) -> bool:
    """Send ``text`` to the WhatsApp account at ``phone`` (E.164, leading ``+``).

    Returns ``True`` on success. Raises :class:`WhatsAppSendError` with a
    ``reason`` code on per-lead failure (engine logs, marks lead failed, moves
    on). Raises :class:`WhatsAppSessionError` on engine-level failure (engine
    self-pauses).
    """
    _, PlaywrightTimeout = _import_playwright()
    page = _ensure_browser()

    # WhatsApp Web's URL endpoint accepts digits only (no leading +).
    phone_digits = phone.lstrip("+")
    if not phone_digits or not phone_digits.isdigit():
        raise WhatsAppSendError(
            "invalid_phone",
            f"Phone {phone!r} is not in valid E.164 format.",
        )

    encoded_text = urllib.parse.quote(text)
    target_url = f"{WA_WEB_URL}/send?phone={phone_digits}&text={encoded_text}"

    try:
        page.goto(target_url, timeout=30_000)
    except PlaywrightTimeout as e:
        raise WhatsAppSendError("network_timeout", str(e)) from e

    # Wait for either the message input (success path) or an error dialog.
    try:
        page.wait_for_selector(
            f"{MESSAGE_INPUT_SELECTOR}, [data-testid='confirm-popup-content']",
            timeout=20_000,
        )
    except PlaywrightTimeout as e:
        if page.locator(QR_SELECTOR).count() > 0:
            raise WhatsAppSessionError(
                "WhatsApp Web session expired mid-send — please scan QR to reconnect."
            )
        raise WhatsAppSendError(
            "send_confirmation_missing",
            f"Neither message input nor error dialog appeared: {e}",
        ) from e

    body_text = page.content().lower()
    if "phone number shared via url is invalid" in body_text:
        raise WhatsAppSendError(
            "invalid_phone",
            f"WhatsApp reports {phone!r} as invalid.",
        )
    if "phone number not on whatsapp" in body_text:
        raise WhatsAppSendError(
            "not_on_whatsapp",
            f"Number {phone!r} is not registered on WhatsApp.",
        )

    # Send: press Enter in the message input (the URL prefilled the text).
    try:
        page.locator(f"{MESSAGE_INPUT_SELECTOR}:visible").last.press("Enter")
    except PlaywrightTimeout as e:
        raise WhatsAppSendError("send_confirmation_missing", str(e)) from e
    except Exception as e:
        raise WhatsAppSendError(
            "dom_changed",
            f"Message input selector not found or send failed: {e}",
        ) from e

    # Confirm send — wait for an outbound-checkmark indicator.
    try:
        page.wait_for_selector(
            ", ".join(SEND_CONFIRMATION_SELECTORS), timeout=15_000
        )
    except PlaywrightTimeout as e:
        raise WhatsAppSendError(
            "send_confirmation_missing",
            "Outbound message bubble checkmark not detected within 15s.",
        ) from e

    _browser_state["last_activity"] = time.monotonic()
    return True


# Message bubble selectors (WhatsApp Web internal classes -- pragmatic v1).
MESSAGE_ROW_SELECTOR = "div.message-in, div.message-out"
# WhatsApp Web's copyable-text container; its inner_text is the clean message
# body (the timestamp is a sibling, not inside it). The older
# ``span.selectable-text`` class no longer exists in current WhatsApp Web.
MESSAGE_TEXT_SELECTOR = "[data-pre-plain-text]"

# Trailing chat timestamp like " 21:09" or " 9:09 PM" that appears when we have
# to fall back to a whole-bubble inner_text read.
_TRAILING_TIME_RE = re.compile(r"\s*\d{1,2}:\d{2}(\s*[AaPp][Mm])?\s*$")


def _clean_message_text(raw: str) -> str:
    """Normalize a scraped bubble string: collapse newlines, strip a trailing
    chat timestamp if one leaked in from a whole-bubble read. Pure."""
    if not raw:
        return ""
    text = raw.replace("\n", " ").strip()
    return _TRAILING_TIME_RE.sub("", text).strip()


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
                    text = _clean_message_text(texts.last.inner_text())
                else:
                    # Fallback: read the whole bubble and strip the trailing time.
                    text = _clean_message_text(last.inner_text())
            reply = _decide_new_reply(phone, text, incoming)
            if reply is not None:
                with _browser_lock:
                    _last_seen_incoming[phone] = reply
            out[phone] = reply
        except WhatsAppSessionError:
            raise
        except Exception:  # noqa: BLE001 -- one chat's DOM hiccup must not break the poll
            out[phone] = None
    _browser_state["last_activity"] = time.monotonic()
    return out


def maybe_close_idle(idle_minutes: int) -> bool:
    """Close the browser if last activity was longer ago than ``idle_minutes``.

    Returns ``True`` if a close occurred. Called by the engine on its idle tick.
    """
    with _browser_lock:
        last = _browser_state.get("last_activity", 0.0)
        if last == 0.0:
            return False
        elapsed_min = (time.monotonic() - last) / 60.0
        if elapsed_min >= idle_minutes:
            _close_unlocked()
            return True
    return False


def close_browser() -> None:
    """Tear down the browser. Safe to call multiple times."""
    with _browser_lock:
        _close_unlocked()
