#!/bin/bash
# AoL Lead Engager — daily launcher for macOS coordinators.
#
# Double-click this file in Finder. It will:
#   1. Activate the .venv created by setup.command
#   2. Launch the Streamlit dashboard
#   3. Open your default browser to the dashboard URL
#
# Keep this Terminal window open while you use the tool — closing it
# stops the dashboard.

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

if [ ! -d .venv ]; then
  echo "❌ Setup not complete — .venv/ not found."
  echo "   Double-click launchers/setup.command first."
  read -p "Press Enter to close..."
  exit 1
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo
echo "========================================"
echo "Launching AoL Lead Engager dashboard..."
echo "========================================"
echo
echo "Once it loads, your browser will open to http://localhost:8501"
echo "If the browser doesn't open automatically, visit that URL manually."
echo
echo "Keep this window open while you use the tool."
echo "Close this window (or press Ctrl-C) to stop the dashboard."
echo

# --server.headless true keeps Streamlit from trying to open the browser itself
# (we'll do it after a short delay so the server is ready).
streamlit run app.py --server.headless true &
STREAMLIT_PID=$!

# Wait a moment for the server to bind, then open the browser.
sleep 3
open "http://localhost:8501" || true

# Wait on the Streamlit process so the window stays open.
wait $STREAMLIT_PID
