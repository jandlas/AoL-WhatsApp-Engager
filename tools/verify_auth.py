"""Smoke checks for modules/google_auth.

Each check is a top-level function that prints PASS/FAIL with a label.
Run as: python -m tools.verify_auth
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from modules import google_auth


def check_save_token_writes_chmod_0600() -> bool:
    """A fake Credentials object's to_json output ends up on disk with mode 0600."""
    with tempfile.TemporaryDirectory() as d:
        token_path = Path(d) / "user_token.json"
        with patch.object(google_auth, "TOKEN_PATH", token_path):
            class FakeCreds:
                def to_json(self) -> str:
                    return json.dumps({"refresh_token": "x", "scopes": ["spreadsheets"]})
            google_auth._save_token(FakeCreds())
        assert token_path.exists(), "token file missing"
        loaded = json.loads(token_path.read_text())
        assert loaded.get("refresh_token") == "x", f"unexpected content: {loaded}"
        if os.name == "posix":
            mode = stat.S_IMODE(token_path.stat().st_mode)
            assert mode == 0o600, f"expected chmod 0600, got 0o{mode:o}"
    return True


def check_refresh_on_expiry() -> bool:
    """An expired token triggers Credentials.refresh and writes the rotated bundle."""
    with tempfile.TemporaryDirectory() as d:
        token_path = Path(d) / "user_token.json"
        token_path.write_text(json.dumps({
            "refresh_token": "rt-old",
            "token": "at-old",
            "expiry": "2020-01-01T00:00:00",
            "client_id": "cid",
            "client_secret": "csec",
            "token_uri": "https://oauth2.googleapis.com/token",
            "scopes": ["https://www.googleapis.com/auth/spreadsheets"],
        }))

        refresh_called = {"n": 0}

        class FakeCreds:
            expired = True
            refresh_token = "rt-old"
            def refresh(self, request):
                refresh_called["n"] += 1
                self.expired = False
            def to_json(self):
                return json.dumps({"refresh_token": "rt-new", "scopes": ["spreadsheets"]})

        def fake_from_authorized_user_info(info, scopes):
            return FakeCreds()

        with patch.object(google_auth, "TOKEN_PATH", token_path), \
             patch("modules.google_auth.Credentials.from_authorized_user_info", fake_from_authorized_user_info):
            creds = google_auth.get_authenticated_credentials()

        assert refresh_called["n"] == 1, f"refresh called {refresh_called['n']} times, want 1"
        assert not creds.expired, "credentials still marked expired after refresh"
        on_disk = json.loads(token_path.read_text())
        assert on_disk.get("refresh_token") == "rt-new", f"token not rotated on disk: {on_disk}"
    return True


def check_refresh_failure_raises_authrequired() -> bool:
    """A RefreshError during refresh is wrapped as AuthRequiredError."""
    from google.auth.exceptions import RefreshError

    with tempfile.TemporaryDirectory() as d:
        token_path = Path(d) / "user_token.json"
        token_path.write_text(json.dumps({
            "refresh_token": "rt-revoked",
            "token": "at-old",
            "expiry": "2020-01-01T00:00:00",
            "client_id": "cid",
            "client_secret": "csec",
            "token_uri": "https://oauth2.googleapis.com/token",
            "scopes": ["https://www.googleapis.com/auth/spreadsheets"],
        }))

        class FakeCreds:
            expired = True
            refresh_token = "rt-revoked"
            def refresh(self, request):
                raise RefreshError("invalid_grant: Token has been expired or revoked.")
            def to_json(self):
                return "{}"

        def fake_from_authorized_user_info(info, scopes):
            return FakeCreds()

        with patch.object(google_auth, "TOKEN_PATH", token_path), \
             patch("modules.google_auth.Credentials.from_authorized_user_info", fake_from_authorized_user_info):
            try:
                google_auth.get_authenticated_credentials()
            except google_auth.AuthRequiredError as e:
                assert "token refresh failed" in str(e), f"unexpected msg: {e}"
                return True
        raise AssertionError("AuthRequiredError was not raised")


CHECKS = [
    ("save_token writes chmod 0600", check_save_token_writes_chmod_0600),
    ("get_authenticated_credentials refreshes on expiry", check_refresh_on_expiry),
    ("refresh failure raises AuthRequiredError", check_refresh_failure_raises_authrequired),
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
    print()
    print(f"{len(CHECKS) - failures}/{len(CHECKS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
