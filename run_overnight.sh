#!/usr/bin/env zsh
# 24/7 Overnight Autonomous Watchdog for Capture the Narrative 2026 (NO Campaign)
# Keeps macOS awake with `caffeinate -dimsu` and auto-restarts `daemon.py` if it ever exits.

cd "/Users/manavgargh/Documents/data/Work/capture the narrative/CTN_team_handoff" || exit 1

while true; do
  /usr/bin/caffeinate -dimsu "./.venv/bin/python" "daemon.py" "$@"
  exit_code=$?
  echo "[Watchdog] daemon.py exited with code ${exit_code}. Restarting in 5s..."
  sleep 5
done
