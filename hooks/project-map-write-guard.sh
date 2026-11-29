#!/bin/zsh
# Blocks project-map file writes outside .project-map/ and its own agent memory.
p=$(/usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin).get("tool_input",{}).get("file_path",""))')
case "$p" in
  */.project-map/*|"$HOME"/.claude/agent-memory/project-map/*) exit 0 ;;
esac
print -u2 "project-map may only write under .project-map/ or its memory; blocked: $p"
exit 2
