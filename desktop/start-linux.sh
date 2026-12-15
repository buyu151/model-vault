#!/bin/bash
# AI Models NAS Sync on this Linux PC or laptop (no NAS needed). Run:  bash start-linux.sh
# The app opens in your browser. First start: sets up Python for the app in ~/.local/share/ai-models-nas-sync/venv.
here="$(cd "$(dirname "$0")" && pwd)"
export START_FILE="$here/$(basename "$0")"
venv="${XDG_DATA_HOME:-$HOME/.local/share}/ai-models-nas-sync/venv"
if [ ! -x "$venv/bin/python" ]; then
  echo "First start: setting up Python for the app (one time, about a minute)..."
  py=""
  for c in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      py="$c"; break
    fi
  done
  if [ -z "$py" ]; then
    echo "Python 3.10 or newer is needed. Ubuntu/Debian: sudo apt install python3 python3-venv   Fedora: sudo dnf install python3"
    exit 1
  fi
  mkdir -p "$(dirname "$venv")"
  if ! "$py" -m venv "$venv"; then
    rm -rf "$venv"
    echo "Could not set up Python. Ubuntu/Debian: sudo apt install python3-venv   then run this again."
    exit 1
  fi
fi
exec "$venv/bin/python" "$here/launcher.py" "$@"
