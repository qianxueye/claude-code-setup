#!/usr/bin/python3
"""PreToolUse (Agent) hook: a brief for a subagent that may write states why a subagent does the work and names its task record.

Scope: the brief contains one of the `match` strings of the config, ignoring case ("*" covers every brief). Nothing else is read from
the text, and the session directory does not matter. A brief that only mentions such a string is covered too: precision is the job of
the configured strings, for example full `owner/repo` names.

Declaration: exactly one line that is `Route: read-only` or `Route: subagent; <reason key>; <one sentence>`, without a mark before it.
A subagent route also needs a task record id. Acts only when its config file exists; any error lets the call pass and goes to stderr.
Kill switch: DISPATCH_ROUTE_GUARD=0. Paths: DISPATCH_ROUTE_CONFIG, DISPATCH_ROUTE_LOG.
"""
import json
import os
import re
import sys
import time

TOOLS = os.path.expanduser("~/.claude/tools")
CONFIG = os.environ.get("DISPATCH_ROUTE_CONFIG") or os.path.join(TOOLS, "dispatch-route-guard.json")
LOG = os.environ.get("DISPATCH_ROUTE_LOG") or os.path.join(TOOLS, "dispatch-route-guard.log")
# task-<registry key>-<task name>, both as local-agents-run.py TASK_RE allows them.
RECORD = re.compile(r"(?<![A-Za-z0-9._-])task-[A-Za-z0-9][A-Za-z0-9._-]*-[A-Za-z0-9][A-Za-z0-9._-]*")


def matched(text, match):
    """The configured strings that the brief contains; "*" counts for every brief."""
    low = text.lower()
    return [m for m in match if isinstance(m, str) and m.strip() and (m == "*" or m.lower() in low)]


def declared(text):
    """(kind, reason key) of the only Route line: ("read-only", None), ("subagent", key), or (None, None) if there is no valid one."""
    lines = [x for x in (line.strip() for line in text.split("\n")) if x.startswith("Route:")]
    if len(lines) != 1:
        return None, None
    parts = [x.strip() for x in lines[0][len("Route:"):].split(";", 2)]
    if parts == ["read-only"]:
        return "read-only", None
    if len(parts) == 3 and parts[0] == "subagent" and parts[2]:
        return "subagent", parts[1]
    return None, None


def verdict(payload, cfg):
    """(refusal text or None, log line or None)."""
    ti = payload.get("tool_input") or {}
    text, agent = ti.get("prompt"), ti.get("subagent_type") or "general-purpose"
    if payload.get("tool_name") != "Agent" or payload.get("agent_id") or not isinstance(text, str):
        return None, None
    if agent in (cfg.get("read_only_agents") or []):
        return None, None
    hits, reasons = matched(text, cfg.get("match") or []), cfg.get("reasons") or {}
    if not hits:
        return None, None
    kind, key = declared(text)
    head = "agent=%s match=%s " % (agent, ",".join(hits))
    if kind == "read-only":
        return None, "allow " + head + "route=read-only"
    missing = []
    if kind != "subagent" or key not in reasons:
        missing.append("exactly one line `Route: subagent; <key>; <one sentence>`, with nothing before it and one of these keys: "
                       + "; ".join("%s (%s)" % kv for kv in reasons.items()))
    if not RECORD.search(text):
        missing.append("the id of the task record that holds the brief or the design")
    if not missing:
        return None, "allow " + head + "route=" + key
    return ("Dispatch not sent: the brief mentions %s and this agent may write. Choose the route first.\n"
            "1. Specified work: %s.\n"
            "2. A package that the owner may want to open, steer or review by itself: its own session.\n"
            "3. A subagent, for one of the reasons below. Its brief then needs:\n- %s\n"
            "A brief that changes nothing has the line `Route: read-only` instead."
            % (", ".join(hits), cfg.get("dispatch_tool") or "the project's dispatch tool", "\n- ".join(missing)),
            "deny " + head + "missing=%d" % len(missing))


def main():
    if os.environ.get("DISPATCH_ROUTE_GUARD") == "0" or not os.path.exists(CONFIG):
        return
    payload = json.load(sys.stdin)
    with open(CONFIG, encoding="utf-8") as f:
        refusal, line = verdict(payload, json.load(f))
    if line:
        try:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write("%s %s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), str(payload.get("session_id") or "")[:8], line))
        except OSError as ex:  # the decision stands, only the log line is lost
            sys.stderr.write("dispatch-route-guard: log not written: %s\n" % ex)
    if refusal:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": refusal}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # a broken guard must not stop work
        sys.stderr.write("dispatch-route-guard: %s: %s\n" % (type(ex).__name__, ex))
