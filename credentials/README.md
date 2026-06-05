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
