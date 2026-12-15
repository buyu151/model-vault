#!/bin/bash
# AI Models NAS Sync on this Mac (no NAS needed). Double-click to start; the app opens in your browser.
# If macOS says it can't be opened: right-click the file > Open, or in Terminal run:  bash start-macos.command
# First start: sets up Python for the app in ~/Library/Application Support/AI Models NAS Sync/venv.
here="$(cd "$(dirname "$0")" && pwd)"
export START_FILE="$here/$(basename "$0")"
venv="$HOME/Library/Application Support/AI Models NAS Sync/venv"
if [ ! -x "$venv/bin/python" ]; then
  echo "First start: setting up Python for the app (one time, about a minute)..."
  py=""
  for c in python3.13 python3.12 python3.11 python3.10 /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      py="$c"; break
    fi
  done
  if [ -z "$py" ]; then
    echo
    echo "Python 3.10 or newer is needed. Install it from https://www.python.org/downloads/macos/"
    echo "(or with Homebrew: brew install python), then double-click this file again."
    read -r -p "Press Enter to close." _; exit 1
  fi
  mkdir -p "$(dirname "$venv")"
  "$py" -m venv "$venv" || { read -r -p "Could not set up Python. Press Enter to close." _; exit 1; }
fi
"$venv/bin/python" "$here/launcher.py" "$@" || { [ -t 0 ] && read -r -p "Press Enter to close." _; }
