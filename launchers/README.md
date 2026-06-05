# Setup and daily-use guide

This is a step-by-step guide written for **non-technical coordinators**. If you're a developer, see the project's main `README.md` instead.

The tool watches a Google Sheet of leads from your Instagram/Facebook ads and sends a friendly WhatsApp message to each new lead the moment it arrives. After a short AI-driven exchange, it hands the conversation off to you.

This guide covers:
- **Part A** — one-time setup (about 30 minutes; only needed once)
- **Part B** — using the tool every day (one double-click)
- **Part C** — what to do when something goes wrong

---

## Part A — One-time setup

You'll need to do these steps once, in order. Ask anyone technical (a relative, a volunteer) to help on the first try if you're unsure.

### 1. Install Python (one-time)

If you've never installed Python on this computer:

1. Go to https://www.python.org/downloads/
2. Click the big yellow "Download Python 3.x" button
3. Run the installer
4. **On Windows: tick the box that says "Add Python to PATH" before clicking Install**
5. Click "Install Now" and wait for it to finish

### 2. Run the setup script

In Finder (macOS) or File Explorer (Windows), open the `launchers/` folder inside the project.

- **macOS:** Double-click `setup.command`
- **Windows:** Double-click `setup.bat`

A Terminal/Command Prompt window opens and shows progress. This takes a few minutes — it installs everything the tool needs (about 300 MB of files).

When you see **"✓ Setup complete"** at the bottom, press Enter to close the window.

> **If you only want to try the demo (no real WhatsApp sends),** you can run setup with `--demo-only` to skip the heavy WhatsApp downloads. Most coordinators should NOT use this flag.

### 3. Set up Google Sheets access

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

### 4. Tell the tool you want real WhatsApp sends

1. In the project folder, open `.env` (you just edited it above)
2. Find `DEMO_MODE=true` and change it to `DEMO_MODE=false` (so the tool uses real WhatsApp)
3. Save the file

### 5. Log into WhatsApp Web (first time only)

The first time you start the tool in real mode, a Chrome window will open showing the WhatsApp Web QR code. On your phone:

1. Open WhatsApp
2. Go to **Settings → Linked Devices → Link a Device**
3. Scan the QR code shown in the Chrome window

That's it. The tool remembers your login — you won't need to scan again unless WhatsApp specifically asks you to relink (rare; usually only after several weeks of not using it).

You're done with setup.

---

## Part B — Using the tool every day

Once setup is complete, your daily routine is one double-click:

- **macOS:** Double-click `launchers/start_dashboard.command`
- **Windows:** Double-click `launchers/start_dashboard.bat`

A small Terminal/Command Prompt window opens, and after a few seconds your browser opens to the dashboard.

In the dashboard:

1. Go to the **🚀 Engine** tab
2. Click the **▶ Start** button
3. The engine begins watching your Google Sheet for new leads

You can switch to:
- **💬 Conversations** to see who's been messaged today and how each conversation went
- **⚙️ Config** to change the message templates or AI persona (changes apply within a minute, no restart)
- **📊 Eval** to see how well the AI is performing (after the eval has been run at least once)

**When you're done for the day:**

1. Click the **■ Stop** button on the Engine tab
2. Close the browser tab
3. Close the Terminal/Command Prompt window

The tool stops; tomorrow you just double-click the launcher again.

---

## Part C — Troubleshooting

### "The tool won't start"
Check that `setup.command` / `setup.bat` was run successfully — there should be a `.venv` folder in the project. If not, run setup again.

### "The Sheet isn't being read"
Open `setup.log` in the project folder. If you see "Auth required" or "sign in," open Terminal in the project folder and run `python -m tools.connect_sheets` to complete or redo the Google sign-in. If you see "Sheet not found," double-check that `GOOGLE_SHEET_ID` in `.env` matches the ID in your Sheet's URL (the long string between `/d/` and `/edit`).

### "WhatsApp says I need to scan a QR code again"
This means your WhatsApp Web session expired (rare). On the dashboard's Engine tab, you'll see a "session expired" message. Scan the QR code in the Chrome window the tool opens, then click ▶ Start again.

### "A lead failed"
Go to the **💬 Conversations** tab → click the **failed** filter. You'll see why (invalid number, not on WhatsApp, etc.). For some failures you can fix the phone number in your Google Sheet and the tool will try again automatically.

### Anything else
Check `setup.log` and `events.jsonl` in the project folder. The most recent entries usually explain what went wrong. Share both files with whoever set this up for you.

---

## Security — what to know about your Google sign-in

The tool stores your Google sign-in as a small file at `credentials/user_token.json` inside the project folder. This file is what lets the engine read and write your Sheet without asking you to sign in every time. A few things to know:

**What the sign-in can access.** Only your Google Sheets — nothing else. Not Gmail, not Drive files outside Sheets, not Calendar, not Contacts, not your profile. This is enforced by Google, not by us.

**How to revoke access.** If you ever want to disconnect the tool — laptop lost, ending an engagement, just being cautious — open <https://myaccount.google.com/permissions> in a browser, find "AoL Lead Engager" in the list, and click **Revoke**. The tool is locked out immediately, even if someone has a copy of the `user_token.json` file. To reconnect later, just run `python -m tools.connect_sheets` again.

**Don't sync `credentials/` to unencrypted cloud backups.** If you use iCloud, Google Drive, Dropbox, OneDrive, or a similar tool to back up your laptop, exclude the `credentials/` folder from those backups — or encrypt your backups. The `user_token.json` file is what protects access to your Sheet; treat it like a password.

**About the "this app isn't verified" warning.** During the project's initial rollout, the OAuth client is in Google's Testing mode. That's what triggers the warning. The actual sign-in is no less secure than a verified app — Google's review just hasn't run yet. You can safely click through.
