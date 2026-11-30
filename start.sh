#!/usr/bin/env bash
# Runs INSIDE WSL. Don't double-click this directly -- start_stacks.bat
# (Windows side) launches WSL and calls this script for you.
#
# Manages its own private venvs (server + pipeline) via installer/bootstrap_env.sh
# -- doesn't touch or depend on any other Python environment (conda, music_env,
# etc.) you might use elsewhere. First run creates them; every run after that
# just activates and starts.
set -e
cd "$(dirname "$0")"

VENV_DIR="$(bash installer/bootstrap_env.sh)"

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

PORT=8000
( for i in $(seq 1 30); do
    curl -s "http://localhost:${PORT}/api/setup" >/dev/null 2>&1 && { explorer.exe "http://localhost:${PORT}" 2>/dev/null; break; }
    sleep 0.5
  done ) &

# 127.0.0.1, not 0.0.0.0: the UI can write config/secrets and has no login, so it must
# not be reachable from other machines (e.g. when WSL runs in mirrored-network mode).
# WSL's localhost forwarding still lets the Windows browser reach it.
exec uvicorn app:app --host 127.0.0.1 --port "${PORT}"
