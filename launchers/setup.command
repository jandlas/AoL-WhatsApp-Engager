#!/bin/bash
# AoL Lead Engager — one-time setup for macOS coordinators.
#
# Double-click this file in Finder to run. It will:
#   1. Verify python3 is installed
#   2. Create a virtual environment in .venv/
#   3. Install required dependencies + Streamlit (for the dashboard)
#   4. Install Playwright + Chromium (for sending real WhatsApp messages)
#      — skip this step with --demo-only if you only want demo mode
#
# Output also written to setup.log for support.

set -uo pipefail

# Move to the project directory (parent of this script).
cd "$(dirname "$0")/.." || exit 1

LOG=setup.log
exec > >(tee "$LOG") 2>&1

echo
echo "========================================"
echo "AoL Lead Engager — first-time setup"
echo "========================================"
echo

DEMO_ONLY=0
for arg in "$@"; do
  if [ "$arg" = "--demo-only" ]; then
    DEMO_ONLY=1
  fi
done

# --- 1. Check Python ---
if ! command -v python3 >/dev/null 2>&1; then
  echo "❌ Python 3 is not installed."
  echo
  echo "   Download and install Python 3 from:"
  echo "   https://www.python.org/downloads/"
  echo
  echo "   Then double-click this file again."
  read -p "Press Enter to close..."
  exit 1
fi
echo "✓ Python 3 found: $(python3 --version)"

# --- 2. Create venv ---
if [ ! -d .venv ]; then
  echo "Creating virtual environment in .venv/ ..."
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
echo "✓ Virtual environment active"

# --- 3. Upgrade pip + install requirements ---
echo "Upgrading pip ..."
python -m pip install --upgrade pip --quiet

echo "Installing required dependencies ..."
pip install -r requirements.txt --quiet
echo "✓ Required dependencies installed"

echo "Installing Streamlit (dashboard) ..."
pip install streamlit --quiet
echo "✓ Streamlit installed"

# --- 4. Playwright (real-mode WhatsApp) ---
if [ "$DEMO_ONLY" -eq 1 ]; then
  echo
  echo "⚠ --demo-only flag set: skipping Playwright install."
  echo "  (You can only run demo mode. To enable real-mode WhatsApp later,"
  echo "  re-run setup without --demo-only.)"
else
  echo
  echo "Installing Playwright + Chromium (~300 MB; first-time only) ..."
  pip install playwright --quiet
  python -m playwright install chromium
  echo "✓ Playwright + Chromium installed"
fi

# --- 5. Sanity checks ---
echo
echo "Running sanity check ..."
python -c "import yaml, dotenv, langdetect, rich, streamlit; print('  ✓ all packages importable')"

echo ""
echo "=== Final step: connect your Google account ==="
echo ""
if python -m tools.connect_sheets; then
  echo "✓ Google sign-in complete."
else
  echo ""
  echo "⚠ Google sign-in skipped. Run \"python -m tools.connect_sheets\" later"
  echo "  to finish setup. The demo mode will still work without it."
fi

echo
echo "========================================"
echo "✓ Setup complete."
echo "========================================"
echo
echo "Next steps:"
echo "  1. Open .env.example, copy to .env, and fill in your credentials"
echo "     (Google Sheet ID + service account JSON for real mode)."
echo "  2. Double-click launchers/start_dashboard.command to launch."
echo
echo "Log saved to: $LOG"
echo
read -p "Press Enter to close this window..."
