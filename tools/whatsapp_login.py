"""One-time WhatsApp Web login — opens the browser so you can scan the QR.

The engine's send path (`modules/whatsapp._ensure_browser`) *shows* the QR but
does not wait for you to scan it — it bails after ~20s if you're not already
logged in. This helper launches the SAME persistent Chrome profile the engine
uses, opens WhatsApp Web, and polls until the chat list appears (i.e. until you
have scanned the QR with your phone). Once logged in, the session is saved in
the profile and persists across engine restarts, so the engine can then send
without any further interaction.

Usage:
    python -m tools.whatsapp_login
"""
from __future__ import annotations

import sys
import time

from modules.whatsapp import (
    CHAT_LIST_SELECTOR,
    WA_WEB_URL,
    _has_chrome,
    _profile_dir,
)

LOGIN_TIMEOUT_S = 180


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "Playwright not installed. Run: "
            "pip install playwright && playwright install chromium",
            file=sys.stderr,
        )
        return 1

    profile = _profile_dir()
    print(f"Launching browser with profile: {profile}")
    pw = sync_playwright().start()
    ctx = pw.chromium.launch_persistent_context(
        user_data_dir=str(profile),
        headless=False,
        channel="chrome" if _has_chrome() else None,
    )
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(WA_WEB_URL, timeout=30_000)

        if page.locator(CHAT_LIST_SELECTOR).count() > 0:
            print("✓ Already logged in — session is valid.")
            return 0

        print("Scan the QR code in the browser window with your phone:")
        print("  WhatsApp → Settings → Linked Devices → Link a Device")
        print(f"Waiting up to {LOGIN_TIMEOUT_S}s for login...")

        deadline = time.monotonic() + LOGIN_TIMEOUT_S
        while time.monotonic() < deadline:
            if page.locator(CHAT_LIST_SELECTOR).count() > 0:
                print("✓ Logged in — session saved to the profile.")
                time.sleep(3)  # let WhatsApp persist the session to disk
                return 0
            time.sleep(2)

        print("✗ Timed out waiting for QR scan. Re-run to try again.", file=sys.stderr)
        return 1
    finally:
        try:
            ctx.close()
            pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
