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
RECORD = r"(?<![A-Za-z0-9._-])task-[A-Za-z0-9][A-Za-z0-9._]*(?:-[A-Za-z0-9._]+)+"
ROUTE = re.compile(r"^[ \t>*-]*Route:[ \t]*(?:(read-only)|subagent[ \t]*;[ \t]*([^;\r\n]+?)[ \t]*;[ \t]*\S[^\r\n]*?)[ \t]*\r?$", re.M)
SLUG = re.compile(r"(?:github\.com[/:](?:repos/)?|raw\.githubusercontent\.com/|(?<![a-z0-9._/-]))"
                  r"([a-z0-9][a-z0-9-]*)/([a-z0-9._-]*[a-z0-9_-])")
WORD = re.compile(r"[a-z0-9.][a-z0-9._-]*[a-z0-9]")


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def named_projects(text, repos):
    """Registry keys of the projects that the brief names.

    First GitHub slugs and URLs: a fixed slug names its own entries; under an account-wide entry (`owner/<repo>`) any repository
    of that owner counts, narrowed to the entry with a directory of that name. Then, outside those slugs, repository and
    directory names, if they are distinctive (contain - or .). A name that several entries share names all of them.
    """
    slugs, names, owners, dirs = {}, {}, {}, {}
    for key, entry in repos.items():
        if not isinstance(entry, dict):
            continue
        dirs[key] = {os.path.basename(str(entry.get(f) or "").rstrip("/")).lower() for f in ("repo", "wt_parent", "triage_root")} - {""}
        owner, _, name = str(entry.get("gh") or "").lower().partition("/")
        if name == "<repo>":
            owners.setdefault(owner, set()).add(key)
        elif name:
            slugs.setdefault((owner, name), set()).add(key)
        for word in dirs[key] | ({name} if name != "<repo>" else set()):
            if "-" in word or "." in word:
                names.setdefault(word, set()).add(key)
    found = set()

    def take(m):
        owner, name = m.group(1), re.sub(r"\.git$", "", m.group(2))
        keys = slugs.get((owner, name))
        if not keys and owner in owners:
            keys = {k for k in owners[owner] if name in dirs[k]} or owners[owner]
        found.update(keys or ())
        return " " if keys else m.group(0)

    for word in set(WORD.findall(SLUG.sub(take, text.lower()))):
        found |= names.get(re.sub(r"\.git$", "", word), set())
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
    if route and route.group(1):
        return None, "allow " + head + "route=read-only"
    missing = []
    if not route or route.group(2) not in reasons:
        missing.append("a line `Route: subagent; <key>; <one sentence>` with one of these keys: "
                       + "; ".join("%s (%s)" % kv for kv in reasons.items()))
    if not re.search(cfg.get("record_pattern") or RECORD, text):
        missing.append("the id of the task record that holds the brief or the design")
    if not missing:
        return None, "allow " + head + "route=" + route.group(2)
    return ("Dispatch not sent: it names %s and may write there. Choose the route first.\n"
            "1. Specified work: `rdispatch.py run` with a JSON spec on stdin (repo key %s). It keeps a run state, checks the result and "
            "hands it back for collection. A member of an open wave uses `local-agents-run.py run --wave`.\n"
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
