"""Standalone OAuth sign-in command.

Run by setup.command's final step on a fresh install, or by the coordinator
whenever they need to re-authenticate (e.g. after revoking access at
myaccount.google.com). Idempotent — re-running re-authenticates from scratch.

Usage:
    python -m tools.connect_sheets
"""
from __future__ import annotations

import sys

from dotenv import load_dotenv

from modules.google_auth import run_oauth_flow, AuthRequiredError


def main() -> int:
    load_dotenv()
    print("Opening browser for Google sign-in...")
    print("(If a 'this app isn't verified' warning appears,")
    print(" click 'Advanced' then 'Go to AoL Lead Engager (unsafe)' — this is")
    print(" expected during the Testing phase of the OAuth client.)")
    print()
    try:
        run_oauth_flow()
    except AuthRequiredError as e:
        print(f"✗ Sign-in failed: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 — surface the underlying failure
        print(f"✗ Sign-in failed: {type(e).__name__}: {e}", file=sys.stderr)
        print("  (Common causes: no internet; you closed the browser tab;", file=sys.stderr)
        print("   the localhost port was in use. Try again.)", file=sys.stderr)
        return 1
    print("✓ Signed in successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
