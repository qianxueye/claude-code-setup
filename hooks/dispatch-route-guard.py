#!/usr/bin/python3
"""PreToolUse (Agent) hook: a subagent that may write in a registered project needs a stated route and a task record.

The project comes from the brief, not from the session directory, so a session that sits in a scratch folder is covered too.
Projects come from local-agents-run.repos.json. The hook acts only when its config file exists, and fails open on any error.
A writing brief needs a line `Route: subagent; <reason key>; <one sentence>` (or `Route: read-only`) and the id of a task record.
Kill switch: DISPATCH_ROUTE_GUARD=0. Paths: DISPATCH_ROUTE_CONFIG, DISPATCH_ROUTE_REPOS, DISPATCH_ROUTE_LOG.
"""
import json
import os
import re
import sys
import time

TOOLS = os.path.expanduser("~/.claude/tools")
CONFIG = os.environ.get("DISPATCH_ROUTE_CONFIG") or os.path.join(TOOLS, "dispatch-route-guard.json")
REPOS = os.environ.get("DISPATCH_ROUTE_REPOS") or os.path.join(TOOLS, "local-agents-run.repos.json")
LOG = os.environ.get("DISPATCH_ROUTE_LOG") or os.path.join(TOOLS, "dispatch-route-guard.log")
ROUTE = re.compile(r"^[ \t>*-]*Route:[ \t]*(read-only|subagent)\b[ \t]*(?:;[ \t]*([a-z-]+)[ \t]*;[ \t]*(\S.*))?", re.M)


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def named_projects(text, repos):
    """Registry keys of the projects that the brief names, by GitHub slug or by a distinctive directory name (one with - or .)."""
    slugs, names, owners, found = {}, {}, {}, set()
    for key, entry in repos.items():
        if not isinstance(entry, dict):
            continue
        dirs = [os.path.basename(str(entry.get(f) or "").rstrip("/")).lower() for f in ("repo", "wt_parent", "triage_root")]
        dirs = [d for d in dirs if "-" in d or "." in d]
        for d in dirs:
            names.setdefault(d, key)
        owner, _, name = (entry.get("gh") or "").lower().partition("/")
        if name == "<repo>":
            # One entry for a whole account; an entry with its own repository directory covers only that one.
            if not any(d == os.path.basename(str(entry.get("triage_root") or "")).lower() for d in dirs):
                owners.setdefault(owner, key)
        elif name:
            slugs.setdefault(owner + "/" + name, key)
            names.setdefault(name, key)
    low = text.lower()
    for word in set(re.findall(r"[a-z0-9.][a-z0-9._-]*[a-z0-9]", low)):
        if word in names:
            found.add(names[word])
    for owner, name in set(re.findall(r"(?<![a-z0-9._/-])([a-z0-9][a-z0-9-]*)/([a-z0-9][a-z0-9._-]*[a-z0-9])", low)):
        key = slugs.get(owner + "/" + name) or names.get(name) or owners.get(owner)
        if owner in owners and key:
            found.add(key)
    return found


def verdict(payload, cfg, repos):
    """(refusal text or None, one log line or None)."""
    ti = payload.get("tool_input") or {}
    if payload.get("tool_name") != "Agent" or payload.get("agent_id") or not isinstance(ti.get("prompt"), str):
        return None, None
    kind, text = ti.get("subagent_type") or "general-purpose", ti["prompt"]
    if kind in cfg.get("read_only_agents", []):
        return None, None
    listed = cfg.get("projects") or []
    keys = sorted(k for k in named_projects(text, repos)
                  if ("*" in listed or k in listed) and k not in (cfg.get("exempt_projects") or []))
    if not keys:
        return None, None
    route, reasons = ROUTE.search(text), cfg.get("reasons") or {}
    head = "agent=%s projects=%s " % (kind, ",".join(keys))
    if route and route.group(1) == "read-only":
        return None, "allow " + head + "route=read-only"
    missing = []
    if not route or route.group(2) not in reasons:
        missing.append("a line `Route: subagent; <key>; <one sentence>` with one of these keys: "
                       + "; ".join("%s (%s)" % kv for kv in reasons.items()))
    if not re.search(cfg.get("record_pattern") or r"\btask-[a-z0-9]+(?:-[a-z0-9]+)+\b", text):
        missing.append("the id of the task record that holds the brief or the design")
    if not missing:
        return None, "allow " + head + "route=" + route.group(2)
    return ("Dispatch not sent: it names %s and may write there. Choose the route first.\n"
            "1. Specified work: the dispatch tool (`local-agents-run.py new`, then `run --repo %s`, or `rdispatch.py run`). "
            "It keeps a record, a run state and a collection check.\n"
            "2. A package that the owner may want to open, steer or review by itself: its own session.\n"
            "3. A subagent, only for one of the reasons below. Its brief then needs:\n- %s\n"
            "A brief that changes nothing says `Route: read-only`." % (", ".join(keys), keys[0], "\n- ".join(missing)),
            "deny " + head + "missing=%d" % len(missing))


def main():
    if os.environ.get("DISPATCH_ROUTE_GUARD") == "0" or not os.path.exists(CONFIG):
        return
    payload = json.load(sys.stdin)
    refusal, line = verdict(payload, load(CONFIG), load(REPOS))
    if line:
        try:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write("%s %s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), str(payload.get("session_id") or "")[:8], line))
        except OSError:
            pass
    if refusal:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": refusal}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # a broken guard must not stop work
        sys.stderr.write("dispatch-route-guard: %s: %s\n" % (type(ex).__name__, ex))
