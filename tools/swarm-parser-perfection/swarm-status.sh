#!/usr/bin/env bash
# Show status of all agent panes in the Parser Perfection Swarm
set -euo pipefail

SESSION="parser-perfection"

# Check if session exists
if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "Error: tmux session '$SESSION' not found."
  echo "Run ./launch-swarm.sh first."
  exit 1
fi

echo "================================================================"
echo "       PARSER PERFECTION SWARM STATUS"
echo "================================================================"
echo ""

# Pane layout (0-indexed):
#   0=orchestrator  1=diagnostician  2=fixer
#   3=validator     4=auditor        5=investigator
PANES=(0 1 2 3 4 5)
ROLES=(orchestrator diagnostician fixer validator auditor investigator)
WAVES=("all" "1 (diagnose)" "2 (fix)" "3 (verify)" "3 (verify)" "1 (diagnose)")

printf "  %-14s %-6s %-16s %s\n" "ROLE" "PANE" "WAVE" "LAST OUTPUT"
printf "  %-14s %-6s %-16s %s\n" "--------------" "------" "----------------" "--------------------"

for i in "${!PANES[@]}"; do
  pane="${PANES[$i]}"
  role="${ROLES[$i]}"
  wave="${WAVES[$i]}"

  # Capture last non-empty line from pane
  last_line=$(tmux capture-pane -t "$SESSION:main.$pane" -p | grep -v '^$' | tail -1)

  # Truncate if too long
  if [[ ${#last_line} -gt 50 ]]; then
    last_line="${last_line:0:47}..."
  fi

  printf "  %-14s %-6s %-16s %s\n" "$role" "$((pane + 1))" "$wave" "$last_line"
done

echo ""
echo "----------------------------------------------------------------"
echo "Commands:"
echo "  Attach:    tmux attach -t $SESSION"
echo "  Send:      ./send-to-agent.sh <role> \"<message>\""
echo "  Broadcast: ./broadcast.sh \"<message>\""
echo "  Kill:      ./kill-swarm.sh"
echo ""
echo "Wave Protocol:"
echo "  Wave 1: DIAGNOSE  - diagnostician + investigator"
echo "  Wave 2: FIX       - fixer"
echo "  Wave 3: VERIFY    - validator + auditor"
echo "  Loop back to Wave 1 until coverage = 100%"
