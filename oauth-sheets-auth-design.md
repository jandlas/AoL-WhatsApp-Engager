# OAuth Google Sheets auth — design

**Status:** draft / pending user review
**Date:** 2026-06-03
**Replaces:** service-account JSON auth path (locked decision #12 in `CLAUDE.md`)
**Author context:** Brainstormed in-session with the project owner. All decisions in the **Decisions locked** section have explicit user sign-off.

---

## Context

The current Google Sheets auth path uses a service-account JSON key dropped at `credentials/google-service-account.json`. Onboarding a non-engineer coordinator to this path requires a 12-step Google Cloud Console walkthrough (project creation, enabling APIs, service account creation, JSON key download, Sheet sharing). The walkthrough is documented in `launchers/README.md` Part A and has been validated as too engineering-heavy for the intended audience.

This design switches the Sheets auth to OAuth "Sign in with Google" via Google's Installed App flow. The coordinator's setup becomes: install Python → run `setup.command` → a browser opens, they sign in with their Google account, the tool now has access to their Sheets within a narrow scope. The 12-step Console walkthrough is eliminated.

The developer's one-time work is creating a single OAuth client in their own GCP project; the client_id and client_secret are bundled with the app (per Google's documented pattern for installed apps, where the "secret" is not actually secret).

## Decisions locked

| # | Decision | Rationale |
|---|---|---|
| 1 | OAuth-only auth. Service-account path is fully removed. | Simpler code (one auth path), simpler docs, no env-var-to-select-a-mode. The eval harness does not touch Sheets, so there is no CI requirement for the service-account path. |
| 2 | Ship in Google's "Testing" mode for now; promote to "Production" later if rollout grows. | Testing mode supports up to 100 allowlisted Google accounts at no cost. Production verification (required for >100 unallowlisted users with restricted scopes) requires app review and possibly a $500–$15k+ CASA assessment. Promoting later does not require code changes — the OAuth client flips status in the Console. |
| 3 | Scope: `https://www.googleapis.com/auth/spreadsheets` only. No `drive.readonly`, no `openid`, no `email`. | Narrowest scope that supports the engine's actual operations (Sheet read by ID + cell writes). Narrower scope = better privacy story, simpler future verification, smaller blast radius if a token is compromised. |
| 4 | Token file at `credentials/user_token.json`, chmod 0600 immediately after every write. | Standard installed-app pattern. chmod 0600 ensures other users on a shared laptop cannot read the file. Windows best-effort (NTFS does not honor POSIX permissions identically); documented as a limitation. |
| 5 | First-run sign-in happens during `setup.command`'s final step. | One-time, in-context event during install. Dashboard and engine never need an auth UI — by the time they run, the token already exists. |
| 6 | Bundled OAuth client. `client_id` and `client_secret` are committed to `.env.example`. | Per Google's docs for installed apps, the desktop "secret" is not actually secret. Bundling eliminates per-install GCP setup, which is the whole point of this redesign. |
| 7 | No email logging or display anywhere — neither in `tools.connect_sheets` output nor in engine startup. | Without the `openid` scope there is no `id_token` in the OAuth response, so the email is not available to the app at all (this is OIDC behavior, not a choice we can opt out of). Coordinator's confirmation of which account they signed in with happens entirely in Google's own consent screen during the OAuth dance. After consent, `tools.connect_sheets` prints "✓ Signed in successfully." and the engine logs "authenticated (account info not requested for privacy)". |
| 8 | Security documentation added to `launchers/README.md`. | Covers token-file-revocation workflow, why the "unverified app" warning is safe to proceed past, and the "don't sync `credentials/` to unencrypted cloud backups" caveat. |

## Architecture

```
                   ┌──────────────────────────┐
                   │ launchers/setup.command  │
                   │ launchers/setup.bat      │
                   └──────────┬───────────────┘
                              │ (last step)
                              ▼
                   ┌──────────────────────────┐
                   │ tools/connect_sheets.py  │
                   │  (CLI: run OAuth flow)   │
                   └──────────┬───────────────┘
                              │
                              ▼
        ┌─────────────────────────────────────────────┐
        │           modules/google_auth.py            │
        │                                             │
        │  get_authenticated_credentials() →          │
        │    Credentials                              │
        │                                             │
        │  - Load credentials/user_token.json         │
        │  - Refresh if expired                       │
        │  - Save back if rotated, chmod 0600         │
        │  - Raise AuthRequiredError on failure       │
        │                                             │
        │  run_oauth_flow() →                         │
        │    runs InstalledAppFlow, writes token      │
        └──────────┬──────────────────────────────────┘
                   │
                   │ called by
                   ▼
        ┌─────────────────────────────────────────────┐
        │         modules/sheet_watcher.py            │
        │                                             │
        │  _open_worksheet() now calls                │
        │  google_auth.get_authenticated_credentials()│
        │  instead of the removed _load_credentials() │
        │                                             │
        │  google_auth.AuthRequiredError              │
        │   → exceptions.SheetAuthRequiredError       │
        │     (subclass of SheetUnavailableError;     │
        │      typed dispatch for engine recovery)    │
        └──────────┬──────────────────────────────────┘
                   │
                   │ consumed (unchanged) by
                   ▼
              engine.py  /  app.py  /  tools/*
```

The new module owns the credential lifecycle exclusively. `sheet_watcher.py` becomes thinner — it loses the ~40-line `_load_credentials` function and gains a single import.

## Components

| File | Change | Approx |
|---|---|---|
| `modules/google_auth.py` | **New.** Public surface: `get_authenticated_credentials() -> google.oauth2.credentials.Credentials`, `run_oauth_flow() -> Credentials`, `AuthRequiredError` (exception). Internals: `_load_token()`, `_save_token(creds)` (atomic write + chmod 0600), `_refresh_if_needed(creds)`. Reads `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` from env. | ~80 lines |
| `tools/connect_sheets.py` | **New.** Module-runnable: `python -m tools.connect_sheets`. Calls `google_auth.run_oauth_flow()`, prints success/error, exits 0/non-zero. On success prints "✓ Signed in successfully." (no email — see decision #7). | ~40 lines |
| `modules/sheet_watcher.py` | **Modified.** Remove `_load_credentials` (~40 lines). `_open_worksheet`: import and call `google_auth.get_authenticated_credentials()`. Scopes list narrows to `["https://www.googleapis.com/auth/spreadsheets"]`. Wrap `AuthRequiredError` as `SheetUnavailableError` with remediation pointing to `tools.connect_sheets`. Update all existing `SheetUnavailableError` remediation strings that mention service accounts. | net –30 lines |
| `launchers/setup.command` | **Modified.** Add a final step after Python + pip install: invoke `python -m tools.connect_sheets`. If it exits non-zero (no network, user closed browser), print "Google sign-in skipped — run `python -m tools.connect_sheets` later to finish setup" and exit 0 (do not block the demo path). | +~6 lines |
| `launchers/setup.bat` | **Modified.** Same change as `.command`. Windows mirror. | +~6 lines |
| `launchers/README.md` Part A | **Rewritten.** The 12-step GCP walkthrough collapses into one paragraph describing what happens when `setup.command` opens the browser (sign in, click past "unverified app", click Allow). New "Security" sub-section: how to revoke (`myaccount.google.com/permissions`), why the unverified warning is safe to proceed past, "don't sync `credentials/` to unencrypted cloud backups." | net –40 lines, +20 lines |
| `credentials/README.md` | **Rewritten.** Describes `user_token.json` (gitignored, contains the OAuth refresh token), how to re-sign-in (delete file + run `tools.connect_sheets`), what not to do (commit it, share it, backup to unencrypted cloud). | ~10 lines |
| `.env.example` | **Modified.** Remove `GOOGLE_CREDENTIALS_PATH`, `GOOGLE_SHEETS_CREDENTIALS_JSON`. Keep `GOOGLE_SHEET_ID`. Add `GOOGLE_OAUTH_CLIENT_ID=<bundled value>` and `GOOGLE_OAUTH_CLIENT_SECRET=<bundled value>` with a comment explaining the desktop-OAuth "secret-not-actually-secret" rationale. | ~3 lines diff |
| `requirements.txt` | **Modified.** Add `google-auth-oauthlib>=1.2`. (`gspread` and `google-auth` already pinned from the service-account flow.) | +1 line |
| `modules/exceptions.py` | **Modified.** Add `SheetAuthRequiredError(SheetUnavailableError)` — typed marker for the engine's auto-recovery dispatch (see Data flow / refresh-failure path). | +3 lines |
| `CLAUDE.md` | **Modified.** Update locked decision #12 to reflect the OAuth path. Session log entry for this design + implementation. | small |

**Untouched:** `engine.py`, `app.py`, `tools/{status,events,conversations,stats,eval}.py`, `eval/*`, `modules/{conversation,exceptions,llm_client,ai_responder,program_resolver,whatsapp}.py`, `prompts/*`, `config.yaml`, `config.py`, `providers.py`.

## Data flow

### First-time sign-in (during `setup.command`)

1. `setup.command` invokes `python -m tools.connect_sheets`.
2. `tools.connect_sheets` calls `google_auth.run_oauth_flow()`.
3. `google_auth` reads `GOOGLE_OAUTH_CLIENT_ID` + `GOOGLE_OAUTH_CLIENT_SECRET` from `.env`, builds a `Flow` configured with the desktop loopback redirect (`http://localhost:<picked_port>`) and scope `[https://www.googleapis.com/auth/spreadsheets]`.
4. `Flow.run_local_server()` opens the default browser to Google's consent screen, spins up a one-shot localhost HTTP server on the picked port.
5. Coordinator signs in, sees the "unverified app" interstitial (Testing-mode behavior — locked decision #2), clicks past, sees the consent screen ("See, edit, create, and delete your spreadsheets in Google Drive"), clicks Allow.
6. Google redirects to `http://localhost:<port>/?code=...`. The local server captures the code; the browser displays "You may now close this window."
7. `Flow` exchanges the code for `{access_token, refresh_token, expiry}` (no `id_token` — the `openid` scope was not requested).
8. `google_auth._save_token(creds)` writes the bundle to `credentials/user_token.json` via `tempfile` + `os.replace` (atomic), then `os.chmod(0o600)`.
9. `tools.connect_sheets` prints "✓ Signed in successfully.", exits 0.

### Steady-state poll

1. Engine loop: `_poll_new_leads_due` → `_do_poll_new_leads` → `sheet_watcher.get_new_leads()` → `_get_worksheet()`.
2. First call per process: `_open_worksheet()` → `google_auth.get_authenticated_credentials()`.
3. `google_auth` reads `credentials/user_token.json`, constructs `Credentials.from_authorized_user_info(...)`.
4. If `credentials.expired` and `credentials.refresh_token` exists: `credentials.refresh(Request())`. Google issues a fresh access token. If the bundle was rotated, `_save_token(creds)` writes it back with chmod 0600.
5. Returns `Credentials` to `sheet_watcher._open_worksheet`, which passes them to `gspread.authorize()` and opens the Sheet by `GOOGLE_SHEET_ID`.
6. `_get_worksheet` caches the gspread worksheet handle for the process lifetime (existing behavior). Subsequent polls reuse the cached handle — no token reads/refreshes happen until gspread surfaces a 401, at which point the next poll re-enters the refresh path.

### Refresh failure (revoked, dormant-expired, clock skew)

1. `credentials.refresh()` raises `google.auth.exceptions.RefreshError`.
2. `google_auth.get_authenticated_credentials` catches it, raises `google_auth.AuthRequiredError("token refresh failed: <reason>")`.
3. `sheet_watcher._open_worksheet` catches `AuthRequiredError`, re-raises as `modules.exceptions.SheetAuthRequiredError("Google sign-in expired or was revoked.", remediation="Run python -m tools.connect_sheets to sign back in.")`. `SheetAuthRequiredError` is a new subclass of the existing `SheetUnavailableError` — typed dispatch, no string-matching on remediation messages.
4. Engine's existing failure-emission path takes over — `poll_leads_error` event, dashboard surfaces remediation string.
5. **New behavior:** the engine has a dedicated `except SheetAuthRequiredError` arm in its poll loop. On hit, it calls `sheet_watcher.reset_client()` before continuing — the next poll re-reads `user_token.json` from disk. After the coordinator re-runs `tools.connect_sheets`, the engine recovers automatically with no restart. Other `SheetUnavailableError` subtypes fall through to the existing handling.

## Error handling

| Failure | Detection | Surface |
|---|---|---|
| OAuth client_id/secret missing from `.env` | env check at `google_auth` load | `SheetUnavailableError` — remediation: *"Copy `.env.example` to `.env` — the OAuth client values are pre-filled there."* |
| No `user_token.json` | `google_auth._load_token` | `SheetUnavailableError` — remediation: *"Run `python -m tools.connect_sheets` to sign in."* |
| `user_token.json` malformed | `json.load` raises | Same as above with phrasing *"Token file is unreadable — delete `credentials/user_token.json` and run `python -m tools.connect_sheets`."* |
| Refresh-token revoked or 6-month dormant expiry | `Credentials.refresh()` → `RefreshError` | `SheetUnavailableError` — remediation: *"Google sign-in was revoked or expired. Run `python -m tools.connect_sheets` to sign back in."* |
| `InstalledAppFlow` fails during sign-in | top-level try/except in `tools.connect_sheets` | Print readable line ("Couldn't reach Google" / "Sign-in cancelled" / "Port :NNNN in use — retry"), exit non-zero. `setup.command` already prints the "skipped, run later" message on non-zero exit. |
| `os.chmod(0o600)` fails on Windows | `_save_token` chmod call | Log warning, do not raise. Windows stores the file under `%USERPROFILE%`, which is per-user. Documented as a limitation in `launchers/README.md` Security section. |

## Testing

The repo has no pytest suite; verification matches the existing Phase 1–8 style (`python -m py_compile` + ad-hoc smoke scripts).

### Programmatic smoke — `tools/verify_auth.py` (new)

Three internal paths exercised without contacting Google:

1. **First-run write.** Monkey-patch `InstalledAppFlow.from_client_config(...).run_local_server()` to return a fake `Credentials`. Call `google_auth.run_oauth_flow()`. Assert `credentials/user_token.json` exists, parses, has expected keys, and `stat().st_mode & 0o777 == 0o600`.
2. **Refresh on expiry.** Write a fake token file with `expired=True`. Monkey-patch `Credentials.refresh()` to bump the access token and expiry. Call `google_auth.get_authenticated_credentials()`. Assert the file was rewritten, returned credentials are non-expired, chmod is still `0o600`.
3. **Refresh failure → wrapped error.** Write a fake expired token file. Monkey-patch `Credentials.refresh()` to raise `RefreshError`. Assert `google_auth.get_authenticated_credentials()` raises `AuthRequiredError`. Assert `sheet_watcher._open_worksheet()` wraps it as `SheetUnavailableError` with the expected remediation substring.

### Manual smoke (real Google account, real Sheet)

One-time during implementation:

1. `python -m tools.connect_sheets` → browser opens → sign in → confirm file written and chmod 0600.
2. `python -c "from modules.sheet_watcher import validate_schema; validate_schema(); print('schema OK')"` — end-to-end auth + open + schema check. (The earlier `_ws_cache['client_email']` print is dropped — OAuth tokens do not carry an email since we did not request `email` scope.)
3. `python engine.py --once` against a synthetic-data Sheet — confirm one full poll executes without auth errors.
4. Revoke at `myaccount.google.com/permissions`. Re-run step 2. Confirm `SheetUnavailableError` surfaces with revocation remediation.
5. Re-run `python -m tools.connect_sheets`. Confirm engine's `reset_client` auto-recovery brings the next poll back online without restart.

### Regression checks on untouched code

- `python -m py_compile engine.py app.py modules/*.py tools/*.py eval/*.py` — syntactic.
- `python -m tools.status` / `events tail` / `stats --today` — CLI tools still render.
- `python eval/run_eval.py --prompts v1 --cases case_01_english_general` — eval harness imports still resolve.

## Out of scope / known limitations

- Cross-platform `chmod` semantics. Windows is documented best-effort; not validated programmatically.
- Soak testing token refresh under real Google rate limits / network instability.
- Concurrent multi-process token rewrites (engine + dashboard running simultaneously). Only one process writes `user_token.json` after first-run; refreshes are infrequent. A race is theoretically possible but unguarded in v1 — documented as known limitation.
- Production OAuth verification. Deferred until rollout requires it (per decision #2). When that time comes, this design does not need to change — only the OAuth client's status in the Console flips.

## Implementation order (broad strokes)

The detailed step-by-step lives in the implementation plan (writing-plans skill, next phase). At the design level:

1. Add `google-auth-oauthlib` to `requirements.txt`; install in venv.
2. Add `SheetAuthRequiredError` to `modules/exceptions.py`.
3. Write `modules/google_auth.py` with the public surface defined above (including the local `AuthRequiredError`).
4. Write `tools/connect_sheets.py`.
5. Write `tools/verify_auth.py`. Run it; ensure all three monkey-patched paths pass.
6. Modify `modules/sheet_watcher.py` — remove `_load_credentials`, swap `_open_worksheet` to call into `google_auth`, narrow scopes, update remediation strings, wrap `AuthRequiredError` as `SheetAuthRequiredError`.
7. Modify `engine.py` — add the `except SheetAuthRequiredError` arm in the poll loop, calling `sheet_watcher.reset_client()` on hit.
8. Modify `launchers/setup.command` and `setup.bat` — append the connect_sheets invocation.
9. Rewrite `launchers/README.md` Part A and add the Security section.
10. Rewrite `credentials/README.md`. Update `.env.example`.
11. Update `CLAUDE.md` locked decision #12 + add session log entry.
12. Manual smoke per Testing section. Document outcomes inline in the session log.

## CLAUDE.md decision-change note

Locked decision #12 currently reads: *"Google Sheets access via service account + JSON key. One-time setup: create a Cloud project, enable Sheets + Drive APIs, create service account, share the target Sheet with the service account email, drop the JSON at `credentials/google-service-account.json` (gitignored). Schema validation on engine startup. Structured `SheetUnavailableError` with exact remediation strings."*

After this change, it should read: *"Google Sheets access via OAuth user flow (Installed App). One-time setup: developer creates one OAuth client (Testing mode initially) and bundles `GOOGLE_OAUTH_CLIENT_ID` + `GOOGLE_OAUTH_CLIENT_SECRET` in `.env.example`. Coordinator's `setup.command` invokes `python -m tools.connect_sheets`, which opens the browser, captures their consent, writes a refresh token to `credentials/user_token.json` (gitignored, chmod 0600). Scope: `https://www.googleapis.com/auth/spreadsheets` only. Schema validation on engine startup. Structured `SheetUnavailableError` with exact remediation strings (now pointing at `tools.connect_sheets` for auth issues instead of service-account creation)."*

The session log gets a new row dated when implementation lands, recording: design doc commit, the eight files touched, the manual smoke outcomes, and any deviations from this spec discovered during implementation.
