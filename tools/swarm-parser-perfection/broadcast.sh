#!/usr/bin/env bash
# Broadcast a message to all agent panes
# Usage: broadcast.sh <message>
set -euo pipefail

SESSION="parser-perfection"

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 \"<message>\""
  exit 1
fi

MESSAGE="$*"

# Check if session exists
if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "Error: tmux session '$SESSION' not found."
  echo "Run ./launch-swarm.sh first."
  exit 1
fi

# Use load-buffer + paste-buffer for safe multi-line handling
tmp="$(mktemp "/tmp/swarm_broadcast_XXXXXX.txt")"
printf "%s" "$MESSAGE" > "$tmp"

# Pane layout (0-indexed):
#   0=orchestrator  1=diagnostician  2=fixer
#   3=validator     4=auditor        5=investigator
PANES=(0 1 2 3 4 5)
ROLES=(orchestrator diagnostician fixer validator auditor investigator)

for i in "${!PANES[@]}"; do
  pane="${PANES[$i]}"
  role="${ROLES[$i]}"
  tmux load-buffer "$tmp"
  tmux paste-buffer -t "$SESSION:main.$pane"
  tmux send-keys -t "$SESSION:main.$pane" Enter
  echo "  Broadcast sent to $role (pane $((pane + 1)))"
done

rm -f "$tmp"

echo ""
echo "Message broadcast to all 6 agent panes."
