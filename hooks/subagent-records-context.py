#!/usr/bin/python3
"""SubagentStart hook: inject the records-store rule into every subagent's context."""
import json

RULE = (
    "Return your report in your final message.\n"
    "Text that must persist goes through `/usr/bin/python3 ~/.claude/tools/records.py` "
    "(task-add / add / update) with the text on stdin.\n"
    "Write no .md or .txt files under /private/tmp, /tmp, ~/briefs or ~/.claude/projects."
)

print(json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": RULE}}))
