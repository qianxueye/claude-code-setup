"""Prints node checks of every session as JSON: live ones, the newest finished one, and this session's newest worktree."""
import json
import os
import sys
import time

session = sys.argv[1]
runs = os.path.expanduser("~/.cache/node-check-runs")
KEEP = ("cmd", "node", "head", "worktree", "uncommitted", "started_at", "finished_at", "exit_code", "claude_session")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


now = time.time()
live, last, own = [], None, None
try:
    names = os.listdir(runs)
except OSError:
    names = []
for name in names:
    if not name.endswith(".json"):
        continue
    try:
        with open(os.path.join(runs, name), encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError):
        continue
    if not isinstance(record, dict) or not isinstance(record.get("started_at"), (int, float)):
        continue
    if record.get("claude_session") == session and (own is None or record["started_at"] > own["started_at"]):
        own = record
    state, pid, deadline = record.get("state"), record.get("pid"), record.get("deadline")
    if state in ("waiting", "running"):
        if isinstance(pid, int) and isinstance(deadline, (int, float)) and now <= deadline and alive(pid):
            live.append(record)
    elif state == "done" and isinstance(record.get("finished_at"), (int, float)):
        if last is None or record["finished_at"] > last["finished_at"]:
            last = record

live.sort(key=lambda r: r["started_at"])
pick = lambda r: None if r is None else {k: r.get(k) for k in KEEP}
print(json.dumps({"live": [pick(r) for r in live], "last": pick(last), "own_worktree": None if own is None else own.get("worktree")}))
