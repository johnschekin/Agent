#!/usr/bin/env bash
# Kill the Parser Perfection Swarm tmux session
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SESSION="parser-perfection"

if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "Session '$SESSION' not found — nothing to kill."
  exit 0
fi

# Optionally broadcast shutdown warning first
if [[ "${1:-}" != "--force" ]]; then
  echo "Broadcasting shutdown warning to all agents..."
  "$SCRIPT_DIR/broadcast.sh" "Please commit any WIP and stop. Swarm shutdown in progress." 2>/dev/null || true
  sleep 2
fi

tmux kill-session -t "$SESSION"
echo "Killed session: $SESSION"
