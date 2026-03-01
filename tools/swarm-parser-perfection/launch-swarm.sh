#!/usr/bin/env bash
# Launch the Parser Perfection Swarm — 6-pane tmux session with Claude Code agents
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SESSION="parser-perfection"
PROJECT_DIR="/Users/johnchtchekine/Projects/Agent"

# Kill existing session if present
tmux kill-session -t "$SESSION" 2>/dev/null || true

echo "================================================================"
echo "       LAUNCHING PARSER PERFECTION SWARM"
echo "================================================================"
echo ""

# Create new session — first pane becomes orchestrator (pane 0)
tmux new-session -d -s "$SESSION" -n main -c "$PROJECT_DIR"

# Build a 2x3 grid by splitting methodically.
# After new-session we have pane 0.
#
# Split pane 0 vertically to get top (0) and bottom (1) rows:
tmux split-window -v -t "$SESSION:main.0" -c "$PROJECT_DIR"
# Now: pane 0 = top half, pane 1 = bottom half
#
# Split top half (pane 0) horizontally twice to get 3 columns:
tmux split-window -h -t "$SESSION:main.0" -c "$PROJECT_DIR"
# Now: pane 0 = top-left, pane 1 = top-right, pane 2 = bottom
tmux split-window -h -t "$SESSION:main.1" -c "$PROJECT_DIR"
# Now: pane 0 = top-left, pane 1 = top-middle, pane 2 = top-right, pane 3 = bottom
#
# Split bottom half (pane 3) horizontally twice to get 3 columns:
tmux split-window -h -t "$SESSION:main.3" -c "$PROJECT_DIR"
# Now: pane 3 = bottom-left, pane 4 = bottom-right
tmux split-window -h -t "$SESSION:main.4" -c "$PROJECT_DIR"
# Now: pane 3 = bottom-left, pane 4 = bottom-middle, pane 5 = bottom-right

sleep 0.2

# Final pane mapping (0-indexed):
#   0 = top-left     (orchestrator)
#   1 = top-middle   (diagnostician)
#   2 = top-right    (fixer)
#   3 = bottom-left  (validator)
#   4 = bottom-middle(auditor)
#   5 = bottom-right (investigator)

# Name panes
tmux select-pane -t "$SESSION:main.0" -T "orchestrator"
tmux select-pane -t "$SESSION:main.1" -T "diagnostician"
tmux select-pane -t "$SESSION:main.2" -T "fixer"
tmux select-pane -t "$SESSION:main.3" -T "validator"
tmux select-pane -t "$SESSION:main.4" -T "auditor"
tmux select-pane -t "$SESSION:main.5" -T "investigator"

# Show pane titles in border
tmux set-option -t "$SESSION" pane-border-status top
tmux set-option -t "$SESSION" pane-border-format " #{pane_title} "

echo "Starting Claude Code agents..."

# Pane mapping: role -> tmux 0-indexed pane
declare -A ROLE_PANE=(
  [orchestrator]=0
  [diagnostician]=1
  [fixer]=2
  [validator]=3
  [auditor]=4
  [investigator]=5
)

ROLES=(orchestrator diagnostician fixer validator auditor investigator)

for role in "${ROLES[@]}"; do
  pane="${ROLE_PANE[$role]}"

  # Start Claude Code in the pane
  tmux send-keys -t "$SESSION:main.$pane" "cd '$PROJECT_DIR' && claude" Enter

  echo "  [ok] Started $role agent (pane $((pane + 1)))"

  # Small delay to avoid overwhelming the system
  sleep 0.5
done

# Wait for Claude Code to initialize, then send prompts
echo ""
echo "Waiting for Claude Code to initialize..."
sleep 3

for role in "${ROLES[@]}"; do
  pane="${ROLE_PANE[$role]}"
  prompt_file="$SCRIPT_DIR/prompts/${role}.md"

  if [[ -f "$prompt_file" ]]; then
    tmux load-buffer "$prompt_file"
    tmux paste-buffer -t "$SESSION:main.$pane"
    tmux send-keys -t "$SESSION:main.$pane" Enter
    echo "  [ok] Sent prompt to $role"
  else
    echo "  [warn] No prompt file found: $prompt_file"
  fi

  sleep 0.3
done

# Focus on orchestrator
tmux select-pane -t "$SESSION:main.0"

echo ""
echo "================================================================"
echo "       PARSER PERFECTION SWARM LAUNCHED"
echo "================================================================"
echo ""
echo "All 6 Claude Code agents are starting up."
echo ""
echo "To view the swarm:"
echo "  tmux attach -t $SESSION"
echo ""
echo "Pane layout:"
echo "+--------------+--------------+--------------+"
echo "| orchestrator | diagnostician|    fixer     |"
echo "|   (pane 1)   |   (pane 2)   |   (pane 3)  |"
echo "+--------------+--------------+--------------+"
echo "|  validator   |   auditor    | investigator |"
echo "|   (pane 4)   |   (pane 5)   |   (pane 6)  |"
echo "+--------------+--------------+--------------+"
echo ""
echo "Commands:"
echo "  Send:      ./send-to-agent.sh <role> \"<message>\""
echo "  Broadcast: ./broadcast.sh \"<message>\""
echo "  Status:    ./swarm-status.sh"
echo "  Kill:      ./kill-swarm.sh"
echo ""
echo "Navigation: Ctrl-b + arrow keys    Detach: Ctrl-b + d"
