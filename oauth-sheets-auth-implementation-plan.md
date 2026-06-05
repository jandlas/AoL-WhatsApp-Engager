# OAuth Sheets Auth Implementation Plan (Phase 9)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the service-account JSON auth path for Google Sheets with an OAuth "Sign in with Google" Installed App flow, so a non-technical coordinator can grant access by clicking through a browser sign-in instead of completing a 12-step Google Cloud Console walkthrough.

**Architecture:** New `modules/google_auth.py` owns the OAuth credential lifecycle (token load, save with chmod 0600, refresh, `InstalledAppFlow`). `sheet_watcher.py` becomes thinner — it loses its 40-line `_load_credentials` and imports `google_auth.get_authenticated_credentials()` instead. A new `tools/connect_sheets.py` runs the OAuth dance standalone, invoked as the final step of `setup.command`. A new typed exception `SheetAuthRequiredError(SheetUnavailableError)` lets the engine auto-recover on token revocation without restart.

**Tech Stack:** Python 3.10+, `google-auth-oauthlib`, `gspread`, the project's existing `events.jsonl` failure-emission pipeline.

**Authoritative spec:** `oauth-sheets-auth-design.md` (repo root). If anything in this plan contradicts the spec, the spec wins — pause, update the spec, then update the plan.

**Working directory for all paths in this plan:** the repo root. All file paths are relative to it unless otherwise noted.

---

## Pre-flight setup

This plan assumes the developer has already created one Google Cloud OAuth Desktop client (Testing mode, allowlisted with their own Google account as a test user) and has the `client_id` and `client_secret` values ready to bundle into `.env.example`. Task 11 includes the GCP Console steps if not done yet. Until Task 11 lands, manual smoke (Task 12) can't run end-to-end, but Tasks 1–10 are fully verifiable via the mocked smoke harness (`tools/verify_auth.py`).

---

### Task 1: Add dependency + typed exception

**Files:**
- Modify: `requirements.txt`
- Modify: `modules/exceptions.py`

- [ ] **Step 1: Add `google-auth-oauthlib` to `requirements.txt`**

Open `requirements.txt`. Find the line `google-auth>=2.20`. Add the line below it:

```
google-auth-oauthlib>=1.2
```

- [ ] **Step 2: Install the new dependency**

Run: `.venv/bin/pip install -r requirements.txt`
Expected: prints `Successfully installed google-auth-oauthlib-1.2.x` (or "Requirement already satisfied" if already present).

- [ ] **Step 3: Read `modules/exceptions.py` and locate `SheetUnavailableError`**

Run: `.venv/bin/python -c "import modules.exceptions as e; print(e.SheetUnavailableError.__mro__)"`
Expected: prints the MRO showing `SheetUnavailableError` is defined.

- [ ] **Step 4: Add `SheetAuthRequiredError` subclass**

Open `modules/exceptions.py`. After the `SheetUnavailableError` class definition, add:

```python
class SheetAuthRequiredError(SheetUnavailableError):
    """The OAuth token is missing, malformed, or its refresh failed.

    Typed marker so the engine's poll loop can dispatch auto-recovery
    (calling sheet_watcher.reset_client()) by exception type rather than
    by string-matching remediation messages. Inherits from
    SheetUnavailableError so existing catch-everything error handling
    still works unchanged.
    """
    pass
```

- [ ] **Step 5: Verify the import**

Run: `.venv/bin/python -c "from modules.exceptions import SheetAuthRequiredError, SheetUnavailableError; assert issubclass(SheetAuthRequiredError, SheetUnavailableError); print('OK')"`
Expected: prints `OK`.

- [ ] **Step 6: Commit**

```bash
git add requirements.txt modules/exceptions.py
git commit -m "deps: add google-auth-oauthlib; add SheetAuthRequiredError typed marker"
```

---

### Task 2: First TDD cycle — `google_auth._save_token` with `chmod 0600`

**Files:**
- Create: `tools/verify_auth.py`
- Create: `modules/google_auth.py`

- [ ] **Step 1: Write the failing check in `tools/verify_auth.py`**

Create `tools/verify_auth.py` with this content:

```python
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


CHECKS = [
    ("save_token writes chmod 0600", check_save_token_writes_chmod_0600),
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
```

- [ ] **Step 2: Run the check; verify it fails**

Run: `.venv/bin/python -m tools.verify_auth`
Expected: fails with `FAIL | save_token writes chmod 0600 | ModuleNotFoundError: No module named 'modules.google_auth'` (or `AttributeError` if file exists but is empty).

- [ ] **Step 3: Implement minimal `google_auth.py` with `_save_token`**

Create `modules/google_auth.py`:

```python
"""Google OAuth user-flow credential lifecycle.

Replaces the service-account JSON path. Exposes the credential object
that gspread / google-api consumers need, and runs the InstalledAppFlow
on first run. See ../oauth-sheets-auth-design.md for the full design.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Scope locked per design decision #3 — Sheets read/write, nothing else.
SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/spreadsheets",
)

# Resolved relative to the project root (cwd when running engine.py / app.py
# from the project directory).
TOKEN_PATH = Path("credentials/user_token.json")


class AuthRequiredError(Exception):
    """Raised when the OAuth token is missing, malformed, or refresh failed.

    sheet_watcher catches this and re-raises as
    modules.exceptions.SheetAuthRequiredError, which carries the
    operator-facing remediation string.
    """


def _save_token(creds: Any) -> None:
    """Atomically write the credentials JSON to TOKEN_PATH with chmod 0600.

    Uses tempfile + os.replace (same atomic-write pattern as
    modules.conversation.save_state). On POSIX, sets mode 0600 immediately
    after creating the temp file so the brief window where the file exists
    pre-rename is never world-readable. On Windows, chmod is best-effort
    (NTFS does not honor POSIX permissions identically); a chmod failure
    there is logged at WARNING and does not raise.
    """
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path_str = tempfile.mkstemp(
        dir=TOKEN_PATH.parent,
        prefix=".user_token_",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_path_str)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError as e:
            logger.warning("chmod 0600 failed on token tempfile (%s); continuing", e)
        with os.fdopen(fd, "w") as f:
            f.write(creds.to_json())
        os.replace(tmp_path, TOKEN_PATH)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    try:
        os.chmod(TOKEN_PATH, 0o600)
    except OSError as e:
        logger.warning("chmod 0600 failed on token final path (%s); continuing", e)
```

- [ ] **Step 4: Run the check; verify it passes**

Run: `.venv/bin/python -m tools.verify_auth`
Expected: `PASS | save_token writes chmod 0600` and exit 0.

- [ ] **Step 5: Commit**

```bash
git add modules/google_auth.py tools/verify_auth.py
git commit -m "auth: skeleton google_auth module with chmod-0600 atomic token save"
```

---

### Task 3: Second TDD cycle — `get_authenticated_credentials` (load + refresh on expiry)

**Files:**
- Modify: `tools/verify_auth.py`
- Modify: `modules/google_auth.py`

- [ ] **Step 1: Add the failing check to `tools/verify_auth.py`**

Open `tools/verify_auth.py`. Add this function before the `CHECKS = [...]` list:

```python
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
```

Then add the new check to the `CHECKS` list:

```python
CHECKS = [
    ("save_token writes chmod 0600", check_save_token_writes_chmod_0600),
    ("get_authenticated_credentials refreshes on expiry", check_refresh_on_expiry),
]
```

- [ ] **Step 2: Run the check; verify it fails**

Run: `.venv/bin/python -m tools.verify_auth`
Expected: `FAIL | get_authenticated_credentials refreshes on expiry | AttributeError: module 'modules.google_auth' has no attribute 'get_authenticated_credentials'`.

- [ ] **Step 3: Implement `get_authenticated_credentials` and supporting helpers**

Open `modules/google_auth.py`. At the top of the file, replace the existing imports section with:

```python
"""Google OAuth user-flow credential lifecycle.

Replaces the service-account JSON path. Exposes the credential object
that gspread / google-api consumers need, and runs the InstalledAppFlow
on first run. See ../oauth-sheets-auth-design.md for the full design.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

logger = logging.getLogger(__name__)
```

Then below `_save_token` (at the bottom of the file), add:

```python
def _load_token() -> Credentials:
    """Read TOKEN_PATH into a Credentials object. Raises AuthRequiredError on miss/corrupt."""
    if not TOKEN_PATH.exists():
        raise AuthRequiredError(
            f"No OAuth token at {TOKEN_PATH} — never signed in, or token was deleted."
        )
    try:
        info = json.loads(TOKEN_PATH.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise AuthRequiredError(
            f"OAuth token at {TOKEN_PATH} is unreadable: {e}"
        ) from e
    return Credentials.from_authorized_user_info(info, list(SCOPES))


def get_authenticated_credentials() -> Credentials:
    """Public entry point. Returns ready-to-use Credentials for gspread.

    Loads the cached token, refreshes if expired, rewrites with chmod 0600
    if the bundle was rotated. Raises AuthRequiredError on any failure that
    requires the coordinator to re-run tools.connect_sheets.
    """
    creds = _load_token()
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise AuthRequiredError(
                f"token refresh failed: {e}"
            ) from e
        _save_token(creds)
    return creds
```

- [ ] **Step 4: Run the checks; verify both pass**

Run: `.venv/bin/python -m tools.verify_auth`
Expected:
```
PASS | save_token writes chmod 0600
PASS | get_authenticated_credentials refreshes on expiry

2/2 passed
```

- [ ] **Step 5: Commit**

```bash
git add modules/google_auth.py tools/verify_auth.py
git commit -m "auth: get_authenticated_credentials with cached-token refresh"
```

---

### Task 4: Third TDD cycle — refresh-failure raises `AuthRequiredError`

**Files:**
- Modify: `tools/verify_auth.py`

(No code change to `google_auth.py` is needed if Task 3's `RefreshError → AuthRequiredError` block is in place — this check verifies that path is wired up correctly.)

- [ ] **Step 1: Add the failing check to `tools/verify_auth.py`**

Open `tools/verify_auth.py`. Add this function above the `CHECKS = [...]` list:

```python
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
```

Then update the `CHECKS` list:

```python
CHECKS = [
    ("save_token writes chmod 0600", check_save_token_writes_chmod_0600),
    ("get_authenticated_credentials refreshes on expiry", check_refresh_on_expiry),
    ("refresh failure raises AuthRequiredError", check_refresh_failure_raises_authrequired),
]
```

- [ ] **Step 2: Run all checks; verify all three pass**

Run: `.venv/bin/python -m tools.verify_auth`
Expected:
```
PASS | save_token writes chmod 0600
PASS | get_authenticated_credentials refreshes on expiry
PASS | refresh failure raises AuthRequiredError

3/3 passed
```

- [ ] **Step 3: Commit**

```bash
git add tools/verify_auth.py
git commit -m "auth: verify RefreshError → AuthRequiredError dispatch"
```

---

### Task 5: `run_oauth_flow` and `tools/connect_sheets.py` CLI

**Files:**
- Modify: `modules/google_auth.py`
- Create: `tools/connect_sheets.py`

- [ ] **Step 1: Add `run_oauth_flow` to `modules/google_auth.py`**

Open `modules/google_auth.py`. At the top, add the `InstalledAppFlow` import:

```python
from google_auth_oauthlib.flow import InstalledAppFlow
```

(Place it next to the other `google_auth_oauthlib` / `google.oauth2` imports.)

Below `get_authenticated_credentials` at the bottom of the file, add:

```python
def run_oauth_flow() -> Credentials:
    """Run the InstalledAppFlow — opens the user's browser, captures consent.

    Reads GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET from env.
    Writes the resulting refresh token to TOKEN_PATH (chmod 0600). Returns
    the live Credentials object so the caller can use it immediately.

    Raises AuthRequiredError if the env vars are missing — the OAuth client
    is bundled in .env.example; missing env means the operator never copied
    .env.example to .env.
    """
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise AuthRequiredError(
            "GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET not set in env. "
            "Copy .env.example to .env — the OAuth client values are pre-filled there."
        )

    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }
    flow = InstalledAppFlow.from_client_config(client_config, list(SCOPES))
    creds = flow.run_local_server(port=0)
    _save_token(creds)
    return creds
```

- [ ] **Step 2: Verify `google_auth.py` still imports cleanly**

Run: `.venv/bin/python -c "from modules.google_auth import run_oauth_flow, get_authenticated_credentials, AuthRequiredError, SCOPES; print('imports OK')"`
Expected: prints `imports OK`.

- [ ] **Step 3: Re-run the smoke checks (no regression)**

Run: `.venv/bin/python -m tools.verify_auth`
Expected: `3/3 passed`.

- [ ] **Step 4: Create `tools/connect_sheets.py`**

Create `tools/connect_sheets.py`:

```python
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
```

- [ ] **Step 5: Verify `tools/connect_sheets.py` imports cleanly**

Run: `.venv/bin/python -c "from tools import connect_sheets; print('OK')"`
Expected: prints `OK`. (Do not run `python -m tools.connect_sheets` yet — that would open a real browser; we test that in Task 12.)

- [ ] **Step 6: Commit**

```bash
git add modules/google_auth.py tools/connect_sheets.py
git commit -m "auth: run_oauth_flow + tools.connect_sheets CLI entry"
```

---

### Task 6: Wire `sheet_watcher.py` to `google_auth`

**Files:**
- Modify: `modules/sheet_watcher.py`

- [ ] **Step 1: Read the current `_load_credentials` block to know what's being deleted**

Run: `.venv/bin/python -c "import inspect; from modules import sheet_watcher; print(inspect.getsource(sheet_watcher._load_credentials))"`
Expected: prints the existing ~40-line function. (Just a sanity check that it's there.)

- [ ] **Step 2: Delete `_load_credentials` from `modules/sheet_watcher.py`**

Open `modules/sheet_watcher.py`. Find this block (it spans ~40 lines, from `# ---------- credentials ----------` through the end of `def _load_credentials` and its docstring):

```python
# ---------- credentials ----------

def _load_credentials() -> dict[str, Any]:
    """Load service account credentials from env or file."""
    inline = os.getenv("GOOGLE_SHEETS_CREDENTIALS_JSON", "").strip()
    if inline:
        try:
            decoded = base64.b64decode(inline).decode("utf-8")
            return json.loads(decoded)
        except (ValueError, json.JSONDecodeError) as e:
            raise SheetUnavailableError(
                "GOOGLE_SHEETS_CREDENTIALS_JSON is set but cannot be decoded as base64 JSON.",
                remediation=(
                    "Re-encode the service account JSON: "
                    "base64 -i credentials/google-service-account.json | tr -d '\\n'"
                ),
            ) from e

    path_str = os.getenv(
        "GOOGLE_CREDENTIALS_PATH", "credentials/google-service-account.json"
    ).strip()
    path = Path(path_str)
    if not path.exists():
        raise SheetUnavailableError(
            f"Service account credentials not found at {path}.",
            remediation=(
                "Create a Google Cloud service account, download its JSON key, "
                f"and place it at {path}. See launchers/README.md for the full "
                "walkthrough. Alternatively, set GOOGLE_SHEETS_CREDENTIALS_JSON "
                "(base64-encoded JSON) in .env."
            ),
        )
    try:
        with path.open() as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise SheetUnavailableError(
            f"Failed to read credentials file at {path}: {e}",
            remediation="Verify the file is a valid Google service account JSON key.",
        ) from e
```

Delete the entire block. Keep the `# ---------- worksheet client (cached) ----------` section header that follows.

- [ ] **Step 3: Remove now-unused imports from `modules/sheet_watcher.py`**

At the top of `modules/sheet_watcher.py`, delete the `base64` import. The `import json` and `from pathlib import Path` imports stay (other code uses them).

Change:
```python
import base64
import json
import os
```
To:
```python
import json
import os
```

- [ ] **Step 4: Update the import of exceptions to include `SheetAuthRequiredError`**

Find:
```python
from modules.exceptions import SheetSchemaError, SheetUnavailableError
```

Change to:
```python
from modules.exceptions import (
    SheetAuthRequiredError,
    SheetSchemaError,
    SheetUnavailableError,
)
```

- [ ] **Step 5: Update `_open_worksheet` to use `google_auth`**

Find this block inside `_open_worksheet`:

```python
    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except ImportError as e:
        raise SheetUnavailableError(
            f"gspread / google-auth not installed: {e}",
            remediation="pip install -r requirements.txt",
        ) from e

    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not sheet_id:
        raise SheetUnavailableError(
            "GOOGLE_SHEET_ID is not configured.",
            remediation=(
                "Set GOOGLE_SHEET_ID in .env to the long ID from your Sheet's "
                "URL (docs.google.com/spreadsheets/d/<THIS_PART>/edit)."
            ),
        )

    creds_data = _load_credentials()
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive.readonly",
    ]
    creds = Credentials.from_service_account_info(creds_data, scopes=scopes)
    client = gspread.authorize(creds)

    sa_email = creds_data.get("client_email", "<service account email>")
```

Replace with:

```python
    try:
        import gspread
    except ImportError as e:
        raise SheetUnavailableError(
            f"gspread not installed: {e}",
            remediation="pip install -r requirements.txt",
        ) from e

    from modules import google_auth

    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not sheet_id:
        raise SheetUnavailableError(
            "GOOGLE_SHEET_ID is not configured.",
            remediation=(
                "Set GOOGLE_SHEET_ID in .env to the long ID from your Sheet's "
                "URL (docs.google.com/spreadsheets/d/<THIS_PART>/edit)."
            ),
        )

    try:
        creds = google_auth.get_authenticated_credentials()
    except google_auth.AuthRequiredError as e:
        raise SheetAuthRequiredError(
            f"Google sign-in required: {e}",
            remediation=(
                "Run `python -m tools.connect_sheets` to sign in to your "
                "Google account."
            ),
        ) from e

    client = gspread.authorize(creds)
```

- [ ] **Step 6: Update the gspread-403 remediation to point at `connect_sheets`**

In the same `_open_worksheet` function, find the 403 / "permission" branch:

```python
        if "403" in msg or "permission" in msg:
            raise SheetUnavailableError(
                "Service account does not have access to the Sheet.",
                remediation=(
                    f"Open the Sheet → click Share → paste this email: {sa_email} "
                    "→ grant Editor access."
                ),
            ) from e
```

Replace with:

```python
        if "403" in msg or "permission" in msg:
            raise SheetUnavailableError(
                "The signed-in Google account does not have access to the Sheet.",
                remediation=(
                    "Open the Sheet in your browser and confirm the account "
                    "you signed in with via tools.connect_sheets has at least "
                    "Editor access. To switch accounts, delete "
                    "credentials/user_token.json and re-run "
                    "`python -m tools.connect_sheets`."
                ),
            ) from e
```

And in the fallback `raise SheetUnavailableError` just below it, find:

```python
        raise SheetUnavailableError(
            f"Failed to open Sheet: {e}",
            remediation=(
                f"Verify GOOGLE_SHEET_ID is correct and that the service account "
                f"({sa_email}) has Editor access to the Sheet."
            ),
        ) from e
```

Replace with:

```python
        raise SheetUnavailableError(
            f"Failed to open Sheet: {e}",
            remediation=(
                "Verify GOOGLE_SHEET_ID is correct and that the signed-in "
                "Google account has Editor access to the Sheet."
            ),
        ) from e
```

- [ ] **Step 7: Drop the `_ws_cache['client_email']` field (no longer populated)**

Find:
```python
_ws_cache: dict[str, Any] = {"ws": None, "client_email": None}
```

Change to:
```python
_ws_cache: dict[str, Any] = {"ws": None}
```

Then find the line at the end of `_open_worksheet`:
```python
    _ws_cache["client_email"] = sa_email
    return spreadsheet.sheet1
```

Change to:
```python
    return spreadsheet.sheet1
```

And in `reset_client`, find:
```python
def reset_client() -> None:
    """Drop the cached worksheet handle — next call will re-authenticate."""
    with _ws_lock:
        _ws_cache["ws"] = None
        _ws_cache["client_email"] = None
```

Change to:
```python
def reset_client() -> None:
    """Drop the cached worksheet handle — next call will re-authenticate."""
    with _ws_lock:
        _ws_cache["ws"] = None
```

- [ ] **Step 8: Verify the module imports**

Run: `.venv/bin/python -c "from modules import sheet_watcher; print('OK'); print('_load_credentials still present:', hasattr(sheet_watcher, '_load_credentials'))"`
Expected: prints `OK` and `_load_credentials still present: False`.

- [ ] **Step 9: Commit**

```bash
git add modules/sheet_watcher.py
git commit -m "auth: route sheet_watcher through google_auth; drop service-account path"
```

---

### Task 7: Engine auto-recovery on `SheetAuthRequiredError`

**Files:**
- Modify: `engine.py`

- [ ] **Step 1: Locate the existing poll-leads error handling**

Run: `grep -n "SheetUnavailableError\|poll_leads_error\|_do_poll_new_leads" engine.py | head -20`
Expected: prints the line numbers of `_do_poll_new_leads` (around line 404) and `_do_poll_replies` (around line 464) and any existing exception handling.

- [ ] **Step 2: Read the current `_do_poll_new_leads` body**

Run: `sed -n '400,430p' engine.py`
Expected: shows the function. Confirm it has a `try`/`except` block wrapping the `sheet_watcher.get_new_leads(...)` call.

- [ ] **Step 3: Update the import block at the top of `engine.py`**

Find the line:
```python
from modules.exceptions import SheetSchemaError, SheetUnavailableError
```

Change to:
```python
from modules.exceptions import (
    SheetAuthRequiredError,
    SheetSchemaError,
    SheetUnavailableError,
)
```

(If the import shape is different — single line vs already grouped — adapt to match. Goal: `SheetAuthRequiredError` becomes importable in `engine.py`.)

- [ ] **Step 4: Add the typed-recovery arm to `_do_poll_new_leads`**

Find the `except SheetUnavailableError as e:` block inside `_do_poll_new_leads`. Immediately **before** it (so the more-specific subclass catches first), insert:

```python
        except SheetAuthRequiredError as e:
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
            from modules import sheet_watcher as sw
            sw.reset_client()
            return
```

(If the existing `except SheetUnavailableError` block uses a different `self.emit` shape, mirror that shape exactly. Goal: emit the same event payload as today, then call `reset_client()`.)

- [ ] **Step 5: Verify `engine.py` imports**

Run: `.venv/bin/python -c "import engine; print('OK')"`
Expected: prints `OK`.

- [ ] **Step 6: Commit**

```bash
git add engine.py
git commit -m "engine: auto-recover poll loop on SheetAuthRequiredError via reset_client()"
```

---

### Task 8: Append OAuth step to launcher scripts

**Files:**
- Modify: `launchers/setup.command` (macOS)
- Modify: `launchers/setup.bat` (Windows)

- [ ] **Step 1: Read the current `setup.command`**

Run: `tail -30 launchers/setup.command`
Expected: shows the existing "setup complete" message at the end.

- [ ] **Step 2: Find the existing success line in `setup.command`**

Open `launchers/setup.command`. Locate the line that prints the setup-complete confirmation (typically `echo "✓ Setup complete"` or similar). The new step goes **immediately before** that success message.

- [ ] **Step 3: Insert the OAuth sign-in step in `setup.command`**

Before the success-message line, insert:

```bash
echo ""
echo "=== Final step: connect your Google account ==="
echo ""
if "$VENV_PY" -m tools.connect_sheets; then
  echo "✓ Google sign-in complete."
else
  echo ""
  echo "⚠ Google sign-in skipped. Run \"python -m tools.connect_sheets\" later"
  echo "  to finish setup. The demo mode will still work without it."
fi
```

(`$VENV_PY` is the venv Python the rest of the script uses — adapt the variable name to match what `setup.command` already defined for the venv interpreter. Goal: invoke `connect_sheets` via the venv, not the system Python.)

- [ ] **Step 4: Mirror the same change to `launchers/setup.bat`**

Open `launchers/setup.bat`. Just before its setup-complete echo, insert:

```bat
echo.
echo === Final step: connect your Google account ===
echo.
%VENV_PY% -m tools.connect_sheets
if errorlevel 1 (
    echo.
    echo Google sign-in skipped. Run "python -m tools.connect_sheets" later
    echo to finish setup. The demo mode will still work without it.
) else (
    echo Google sign-in complete.
)
```

(`%VENV_PY%` matches whatever variable `setup.bat` uses for the venv Python.)

- [ ] **Step 5: Syntax-check `setup.command`**

Run: `bash -n launchers/setup.command`
Expected: no output (script is syntactically valid bash).

- [ ] **Step 6: Commit**

```bash
git add launchers/setup.command launchers/setup.bat
git commit -m "launchers: invoke tools.connect_sheets as final setup step"
```

---

### Task 9: Rewrite `launchers/README.md` Part A + Security section

**Files:**
- Modify: `launchers/README.md`

- [ ] **Step 1: Read the current `launchers/README.md`**

Run: `wc -l launchers/README.md && sed -n '/^### 3. Set up Google Sheets access/,/^### 4./p' launchers/README.md`
Expected: shows the existing 12-step GCP walkthrough that needs to collapse.

- [ ] **Step 2: Replace the 12-step GCP walkthrough**

Open `launchers/README.md`. Find the section `### 3. Set up Google Sheets access` and replace its body (everything from "The tool reads leads from your Google Sheet..." through the end of the numbered list, up to but not including the next `###` header) with:

```markdown
The setup script's final step will open your web browser and ask you to sign in to Google. Sign in with the account that owns the Sheet where your leads land.

You may see a screen that says **"Google hasn't verified this app"** — this is expected. Click **"Advanced"**, then click **"Go to AoL Lead Engager (unsafe)"**. The "unsafe" label is Google's default phrasing for apps it hasn't audited; the actual sign-in is secure. You'll then see a consent screen asking the tool to access your Sheets — click **"Allow"**.

After the browser shows "You may now close this window," the setup script will print **"✓ Google sign-in complete."** and finish.

If you accidentally close the browser or your network drops mid-flow, the setup script will say "Google sign-in skipped — run `python -m tools.connect_sheets` later to finish setup." Open Terminal in the project folder and run that command to retry. You only need to sign in once; the tool remembers you after that.

**One more step (the most commonly-missed):** the tool now has permission to read your Sheets at the account level, but it still needs to know **which Sheet** to watch. Add the Sheet ID to `.env`:

1. Open your leads Sheet in a browser. The URL looks like `https://docs.google.com/spreadsheets/d/AB12...XYZ/edit`.
2. Copy the long ID between `/d/` and `/edit`.
3. Open `.env` in the project folder (create it from `.env.example` if it doesn't exist).
4. Set `GOOGLE_SHEET_ID=AB12...XYZ`.
5. Save.
```

- [ ] **Step 3: Add the Security section**

At the end of the file (or in Part C alongside the troubleshooting section, whichever feels more natural in the existing structure), add:

```markdown
## Security — what to know about your Google sign-in

The tool stores your Google sign-in as a small file at `credentials/user_token.json` inside the project folder. This file is what lets the engine read and write your Sheet without asking you to sign in every time. A few things to know:

**What the sign-in can access.** Only your Google Sheets — nothing else. Not Gmail, not Drive files outside Sheets, not Calendar, not Contacts, not your profile. This is enforced by Google, not by us.

**How to revoke access.** If you ever want to disconnect the tool — laptop lost, ending an engagement, just being cautious — open <https://myaccount.google.com/permissions> in a browser, find "AoL Lead Engager" in the list, and click **Revoke**. The tool is locked out immediately, even if someone has a copy of the `user_token.json` file. To reconnect later, just run `python -m tools.connect_sheets` again.

**Don't sync `credentials/` to unencrypted cloud backups.** If you use iCloud, Google Drive, Dropbox, OneDrive, or a similar tool to back up your laptop, exclude the `credentials/` folder from those backups — or encrypt your backups. The `user_token.json` file is what protects access to your Sheet; treat it like a password.

**About the "this app isn't verified" warning.** During the project's initial rollout, the OAuth client is in Google's Testing mode. That's what triggers the warning. The actual sign-in is no less secure than a verified app — Google's review just hasn't run yet. You can safely click through.
```

- [ ] **Step 4: Sanity-check the markdown**

Run: `head -100 launchers/README.md` and confirm the structure still flows top-to-bottom (Part A → Part B → Part C → Security).

- [ ] **Step 5: Commit**

```bash
git add launchers/README.md
git commit -m "docs(launchers): collapse 12-step GCP walkthrough; add Security section"
```

---

### Task 10: Rewrite `credentials/README.md` + update `.env.example`

**Files:**
- Modify: `credentials/README.md`
- Modify: `.env.example`

- [ ] **Step 1: Rewrite `credentials/README.md`**

Open `credentials/README.md`. Replace its entire contents with:

```markdown
# Credentials

After running setup (via `setup.command` / `setup.bat` or `python -m tools.connect_sheets`), this folder will contain `user_token.json` — your saved Google sign-in.

The file is gitignored — it will never be committed.

## Re-signing in

If you ever need to sign in again (account changed, token revoked, file accidentally deleted):

```bash
rm credentials/user_token.json   # optional — overwrites on re-sign-in anyway
python -m tools.connect_sheets
```

## Important

- **Never commit, share, or paste `user_token.json` anywhere.** It grants access to your Google Sheets.
- **Don't include `credentials/` in unencrypted cloud backups** (iCloud, Google Drive, Dropbox, OneDrive). Either exclude this folder or encrypt your backups.
- **To revoke access**, go to <https://myaccount.google.com/permissions>, find "AoL Lead Engager," and click Revoke. The engine is locked out immediately.
```

- [ ] **Step 2: Read the current `.env.example`**

Run: `cat .env.example`
Expected: shows the existing template with `GOOGLE_CREDENTIALS_PATH` / `GOOGLE_SHEETS_CREDENTIALS_JSON` lines among others.

- [ ] **Step 3: Update `.env.example`**

Open `.env.example`. Remove the `GOOGLE_CREDENTIALS_PATH=` line and the `GOOGLE_SHEETS_CREDENTIALS_JSON=` line entirely.

Add the following block (keep the existing `GOOGLE_SHEET_ID` line; place this block next to it):

```
# OAuth client for Google Sign-In. These values are bundled with the app
# on purpose — for a "Desktop app" OAuth client, Google explicitly
# documents that the "client_secret" is NOT a secret (it's embedded in
# the installed app). The actual security boundary is the consent screen
# the user clicks through, not the secrecy of these strings.
#
# If you're cloning this repo to deploy under a different OAuth client,
# replace these values with your own from the Google Cloud Console:
#   APIs & Services → Credentials → Create credentials → OAuth client ID
#   → Application type: Desktop app.
GOOGLE_OAUTH_CLIENT_ID=<paste your desktop OAuth client_id here>
GOOGLE_OAUTH_CLIENT_SECRET=<paste your desktop OAuth client_secret here>
```

(Until Task 11 — manual smoke — provides real values, the placeholders remain. They get replaced with real values in the developer's local `.env`, never in `.env.example` if the repo is public. If you intend to commit real values into `.env.example` for distribution, paste them in now — but be aware that doing so commits them to git history.)

- [ ] **Step 4: Commit**

```bash
git add credentials/README.md .env.example
git commit -m "docs: rewrite credentials/README for OAuth; update .env.example"
```

---

### Task 11: Manual smoke against a real Google account

**Files:**
- Modify: `.env` (local only — not committed)

**Note:** This is the only task that requires a real Google account and an internet connection. It cannot be performed in CI or in an offline session. The developer running this task must have admin access to a Google Cloud project (or be willing to create one) and have a Google account they're willing to sign in with for testing.

- [ ] **Step 1: Create the OAuth Desktop client in Google Cloud Console**

Open <https://console.cloud.google.com/apis/credentials> in a browser, signed in with the developer account that will own the OAuth client.

1. Pick a project (or create one). Enable the **Google Sheets API** (search for it in APIs & Services → Library, click Enable). You don't need the Drive API for this flow.
2. Go to **APIs & Services → OAuth consent screen**. If you haven't done it for this project: pick **External**, fill out app name (`AoL Lead Engager`) and required contact emails, save. Keep the publishing status at **Testing**.
3. In the consent-screen flow's **Test users** section, add the email address of the Google account you'll be testing with. Until the app is verified, only listed test users can complete sign-in.
4. Go to **APIs & Services → Credentials → Create credentials → OAuth client ID → Application type: Desktop app**. Name it anything. Click Create.
5. Copy the **Client ID** and **Client secret** that pop up.

- [ ] **Step 2: Populate `.env`**

In the project folder, copy `.env.example` to `.env` (if not already done), then edit `.env`:

```
GOOGLE_OAUTH_CLIENT_ID=<the client ID you just copied>
GOOGLE_OAUTH_CLIENT_SECRET=<the client secret you just copied>
GOOGLE_SHEET_ID=<the long ID from the URL of a real or synthetic-data Sheet you own>
```

(Important: leave `.env.example` alone — it gets committed; `.env` does not.)

- [ ] **Step 3: Run the sign-in flow**

Run: `.venv/bin/python -m tools.connect_sheets`
Expected:
- A browser tab opens.
- You see the "this app isn't verified" warning. Click Advanced → Go to AoL Lead Engager (unsafe).
- You see the consent screen requesting "See, edit, create, and delete your spreadsheets in Google Drive." Click Allow.
- The browser shows "You may now close this window."
- Terminal prints `✓ Signed in successfully.` and exits 0.

- [ ] **Step 4: Verify `credentials/user_token.json` was written with chmod 0600**

Run: `ls -la credentials/user_token.json && stat -f '%Sp' credentials/user_token.json`
Expected: file exists, mode is `-rw-------` (the `stat` output).

- [ ] **Step 5: End-to-end auth + open + schema check**

Run:
```bash
.venv/bin/python -c "from modules.sheet_watcher import validate_schema; validate_schema(); print('schema OK')"
```
Expected: prints `schema OK`. If the Sheet you pointed at doesn't have all required columns, you'll see `SheetSchemaError` listing the missing ones — that's not an auth failure, just a Sheet shape issue.

- [ ] **Step 6: One full poll against synthetic data**

Run: `.venv/bin/python engine.py --once`
Expected: engine boots, polls the Sheet once, processes any eligible leads, exits cleanly. Watch for any `SheetAuthRequiredError` — there should be none on this path.

- [ ] **Step 7: Test revocation surfacing**

Go to <https://myaccount.google.com/permissions> in a browser, find "AoL Lead Engager" (or whatever name you set in step 1), click Revoke.

Run: `.venv/bin/python -c "from modules.sheet_watcher import reset_client, validate_schema; reset_client(); validate_schema()"`
Expected: raises `SheetAuthRequiredError` (or `SheetUnavailableError`) with remediation text mentioning `python -m tools.connect_sheets`. This proves the revocation path surfaces correctly.

- [ ] **Step 8: Test auto-recovery**

Run: `.venv/bin/python -m tools.connect_sheets` to sign back in. Then re-run the schema check from Step 5. Expected: `schema OK`. This proves the recovery path works.

- [ ] **Step 9: Record outcomes in CLAUDE.md session log**

Open `CLAUDE.md`. Append a new row to the session-log table dated today, summarizing:
- That Phase 9 manual smoke passed for steps 1–8.
- The Sheet ID used for testing (so future smokes can repeat against the same target if useful).
- Any deviations from this plan that surfaced (DOM changes in Google's consent screen, library version mismatches, etc.).

- [ ] **Step 10: Update `CLAUDE.md` locked decision #12 to the post-OAuth wording**

In `CLAUDE.md`, find locked decision #12 (currently flagged as "Revision in progress (Phase 9 design)"). Replace its body with the post-OAuth text from `oauth-sheets-auth-design.md`'s "CLAUDE.md decision-change note" section. Remove the "Revision in progress" callout.

- [ ] **Step 11: Mark Phase 9 ✅ Done in the tracker**

In `CLAUDE.md`'s Phase status tracker table, change the Phase 9 row's Status from `📝 Design complete; implementation not started` to `✅ Done` and set Tag to `v0.2.0`. Update the Total row accordingly.

- [ ] **Step 12: Tag `v0.2.0`**

```bash
git add CLAUDE.md
git commit -m "docs: mark Phase 9 done + manual smoke outcomes"
git tag v0.2.0
```

Push to remote only if the developer explicitly intends to (project convention: pushes are operator-initiated, not part of the build).

---

## Self-review (run before handoff to execution)

Per the writing-plans skill: skim the spec, confirm every section maps to at least one task in this plan.

| Spec section | Covered by | Notes |
|---|---|---|
| Context | (no task; informational) | — |
| Decisions locked #1–8 | Tasks 1–11 implement; design doc is reference | All eight decisions are reflected in the code/doc changes. |
| Architecture (`google_auth.py` central) | Tasks 2–5 | `google_auth.py` written across 4 tasks in TDD style. |
| Components table (10 rows) | Tasks 1, 2, 5, 6, 7, 8, 9, 10, 11 | Every row in the components table has at least one task. Cross-check: `modules/exceptions.py` (Task 1), `modules/google_auth.py` (Tasks 2–5), `tools/connect_sheets.py` (Task 5), `modules/sheet_watcher.py` (Task 6), `engine.py` (Task 7), `launchers/setup.*` (Task 8), `launchers/README.md` (Task 9), `credentials/README.md` + `.env.example` (Task 10), `CLAUDE.md` (Task 11), `requirements.txt` (Task 1). |
| Data flow (first-run / steady-state / refresh-failure) | Tasks 5 / 6 / 7 | First-run = run_oauth_flow + connect_sheets; steady-state = get_authenticated_credentials in sheet_watcher; refresh-failure = SheetAuthRequiredError in engine. |
| Error handling table (6 rows) | Distributed across Tasks 1, 2, 3, 4, 5, 6 | Env-vars-missing (Task 5), no-token (Task 3 via _load_token), malformed token (Task 3), refresh failure (Task 4), flow failure (Task 5 via try/except in connect_sheets), chmod-on-Windows (Task 2 via logged warning). |
| Testing (verify_auth.py + manual smoke) | Tasks 2–4 (verify_auth.py); Task 11 (manual smoke) | Three monkey-patched checks; five-step manual smoke + revocation + recovery. |
| Out of scope | (no task; informational) | Documented in the spec; this plan respects the boundaries. |

**Placeholder scan:** searched plan for `TBD`, `TODO`, "fill in", "later", "appropriate error handling", "similar to". Two intentional uses of placeholder syntax remain: `<paste your desktop OAuth client_id here>` and `<paste your desktop OAuth client_secret here>` in Task 10, which are template values in `.env.example` (not plan placeholders).

**Type / name consistency check:**
- `google_auth.AuthRequiredError` — defined in Task 2, raised in Tasks 3, 4, 5, caught in Tasks 5 (connect_sheets), 6 (sheet_watcher).
- `modules.exceptions.SheetAuthRequiredError` — defined in Task 1, raised in Task 6 (sheet_watcher), caught in Task 7 (engine).
- `google_auth.SCOPES` — defined in Task 2, used in Tasks 3, 5.
- `google_auth.TOKEN_PATH` — defined in Task 2, used in Tasks 2, 3 (via patch), 4 (via patch).
- `google_auth._save_token`, `_load_token`, `get_authenticated_credentials`, `run_oauth_flow` — names match across all tasks.

No name drift detected.
