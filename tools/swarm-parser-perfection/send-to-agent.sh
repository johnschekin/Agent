#!/usr/bin/env bash
# Send a message to a specific agent pane
# Usage: send-to-agent.sh <agent-role> <message>
set -euo pipefail

SESSION="parser-perfection"

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <agent-role> \"<message>\""
  echo "Roles: orchestrator, diagnostician, fixer, validator, auditor, investigator"
  exit 1
fi

AGENT="$1"
shift
MESSAGE="$*"

# Map agent roles to tmux pane indices (0-indexed)
# Layout:
#   0=orchestrator  1=diagnostician  2=fixer
#   3=validator     4=auditor        5=investigator
case "$AGENT" in
  orchestrator)  PANE=0 ;;
  diagnostician) PANE=1 ;;
  fixer)         PANE=2 ;;
  validator)     PANE=3 ;;
  auditor)       PANE=4 ;;
  investigator)  PANE=5 ;;
  *)
    echo "Unknown agent: $AGENT"
    echo "Valid roles: orchestrator, diagnostician, fixer, validator, auditor, investigator"
    exit 1
    ;;
esac

# Check if session exists
if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "Error: tmux session '$SESSION' not found."
  echo "Run ./launch-swarm.sh first."
  exit 1
fi

# Use load-buffer + paste-buffer for safe multi-line message handling
tmp="$(mktemp "/tmp/swarm_send_${AGENT}_XXXXXX.txt")"
printf "%s" "$MESSAGE" > "$tmp"
tmux load-buffer "$tmp"
tmux paste-buffer -t "$SESSION:main.$PANE"
tmux send-keys -t "$SESSION:main.$PANE" Enter
rm -f "$tmp"

echo "Message sent to $AGENT (pane $((PANE + 1)))"
