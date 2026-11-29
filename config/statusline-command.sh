#!/bin/bash
# Claude Code status line (compact, one line):
# model, reasoning effort, git branch, context used/remaining %,
# color-coded context progress bar, session cost.

input=$(cat)

model=$(echo "$input" | jq -r '.model.display_name // "unknown"')
effort=$(echo "$input" | jq -r '.effort.level // empty')
used=$(echo "$input" | jq -r '.context_window.used_percentage // empty')
remaining=$(echo "$input" | jq -r '.context_window.remaining_percentage // empty')
cost=$(echo "$input" | jq -r '.cost.total_cost_usd // empty')
cwd=$(echo "$input" | jq -r '.workspace.current_dir // empty')

# Colors (dimmed, since status line renders on a dim background)
DIM='\033[2m'
RESET='\033[0m'
CYAN='\033[2;36m'
MAGENTA='\033[2;35m'
BLUE='\033[2;34m'
GREEN='\033[2;32m'
YELLOW='\033[2;33m'
RED='\033[2;31m'

# Git branch, skipping optional locks so we never block/write to the repo.
branch=""
if [ -n "$cwd" ] && git --no-optional-locks -C "$cwd" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  branch=$(git --no-optional-locks -C "$cwd" branch --show-current 2>/dev/null)
  if [ -z "$branch" ]; then
    branch=$(git --no-optional-locks -C "$cwd" rev-parse --short HEAD 2>/dev/null)
  fi
fi

bar_width=14
bar=""
used_int=""
remaining_int=""
bar_color="$GREEN"

if [ -n "$used" ]; then
  used_int=$(printf '%.0f' "$used")
  remaining_int=$(printf '%.0f' "${remaining:-0}")
  filled=$(( used_int * bar_width / 100 ))
  [ "$filled" -gt "$bar_width" ] && filled=$bar_width
  empty=$(( bar_width - filled ))

  if [ "$used_int" -ge 90 ]; then
    bar_color="$RED"
  elif [ "$used_int" -ge 70 ]; then
    bar_color="$YELLOW"
  fi

  i=0
  while [ "$i" -lt "$filled" ]; do bar="${bar}#"; i=$((i+1)); done
  i=0
  while [ "$i" -lt "$empty" ]; do bar="${bar}-"; i=$((i+1)); done
fi

cost_fmt=""
[ -n "$cost" ] && cost_fmt=$(printf '%.2f' "$cost")

# Build the format string with %s placeholders for all dynamic values so
# that literal "%" characters in the output never get parsed by printf.
line="${CYAN}%s${RESET}"
args=("$model")

if [ -n "$effort" ]; then
  line="${line} ${DIM}(${RESET}${MAGENTA}%s${RESET}${DIM})${RESET}"
  args+=("$effort")
fi

if [ -n "$branch" ]; then
  line="${line} ${DIM}|${RESET} ${DIM}git:${RESET}${BLUE}%s${RESET}"
  args+=("$branch")
fi

if [ -n "$used_int" ]; then
  line="${line} ${DIM}|${RESET} ${DIM}[${RESET}${bar_color}%s${RESET}${DIM}]${RESET} %s%%/%s%%"
  args+=("$bar" "$used_int" "$remaining_int")
fi

if [ -n "$cost_fmt" ]; then
  line="${line} ${DIM}|${RESET} ${GREEN}\$%s${RESET}"
  args+=("$cost_fmt")
fi

printf "${line}\n" "${args[@]}"
