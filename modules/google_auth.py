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
from google_auth_oauthlib.flow import InstalledAppFlow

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

    fsync is deliberately omitted (unlike conversation.save_state) — the
    token is recoverable via re-auth on next run, so a crash-induced loss
    of the unflushed write is non-catastrophic. Trading durability for
    write latency is fine here.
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
        # Defensive fd handling: if os.fdopen raises before the `with` takes
        # ownership of the descriptor, we close it explicitly so the raw int
        # fd from mkstemp doesn't leak.
        try:
            f = os.fdopen(fd, "w")
        except Exception:
            os.close(fd)
            raise
        with f:
            f.write(creds.to_json())
        os.replace(tmp_path, TOKEN_PATH)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    # Belt-and-suspenders: on POSIX, os.replace preserves source mode so
    # the tempfile-chmod above already gave us 0600. Re-applying here makes
    # the intent obvious and protects against filesystems where replace
    # might not preserve permissions.
    try:
        os.chmod(TOKEN_PATH, 0o600)
    except OSError as e:
        logger.warning("chmod 0600 failed on token final path (%s); continuing", e)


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
    if creds.expired and not creds.refresh_token:
        # Returning stale creds here would push a 401 onto the caller (gspread)
        # with no context. Raise an actionable error instead.
        raise AuthRequiredError(
            "OAuth token is expired and has no refresh token — "
            "re-run `python -m tools.connect_sheets` to sign in again."
        )
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise AuthRequiredError(
                "OAuth token refresh failed — re-run "
                f"`python -m tools.connect_sheets` to re-authenticate: {e}"
            ) from e
        _save_token(creds)
    return creds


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
