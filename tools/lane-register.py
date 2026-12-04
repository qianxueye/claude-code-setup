#!/usr/bin/env python3
"""Register the calling Claude session as the holder of a lane role in the project's roles.json.

Run from a SessionStart hook. Design: docs/lanes.md.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
import time

TITLE = re.compile(r"lane:\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", re.I)


def state_dir():
    """Directory holding roles.json: LANE_STATE_DIR, else the work-owed config's state_dir, else ~/.claude/work-owed."""
    if os.environ.get("LANE_STATE_DIR"):
        return os.path.expanduser(os.environ["LANE_STATE_DIR"])
    cfg = os.environ.get("WORK_OWED_CONFIG") or os.path.expanduser("~/.claude/work-owed/config.json")
    try:
        with open(cfg) as f:
            sd = json.load(f).get("state_dir")
        if sd:
            return os.path.expanduser(sd)
    except (OSError, ValueError, AttributeError):
        pass
    return os.path.expanduser("~/.claude/work-owed")


def role_from_title(title):
    """The role in a session title of the form '<anything> lane: <role> (<purpose>)', or ''."""
    m = TITLE.search(title or "")
    return m.group(1) if m else ""


def title_from_transcript(path):
    """The latest custom-title in the session transcript, or '' (a fresh session may have none yet)."""
    title = ""
    try:
        with open(os.path.expanduser(path)) as f:
            for line in f:
                if '"custom-title"' in line:
                    try:
                        title = json.loads(line).get("customTitle") or title
                    except ValueError:
                        pass
    except (OSError, TypeError):
        pass
    return title


def read_hook_input(stream):
    """The SessionStart hook JSON on stdin ({} when stdin is a terminal or not JSON)."""
    try:
        if stream.isatty():
            return {}
        doc = json.loads(stream.read() or "{}")
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def resolve(args, env, hook):
    """(role, session id, source of the role); the explicit flag wins, then env, then the title."""
    sid = args.session or hook.get("session_id") or env.get("CLAUDE_CODE_SESSION_ID", "")
    title = args.title or env.get("LANE_SESSION_TITLE") or title_from_transcript(hook.get("transcript_path")) or ""
    for src, val in (("--role", args.role), ("LANE_ROLE", env.get("LANE_ROLE", "")), ("title", role_from_title(title))):
        if val:
            return val.strip(), sid, src
    return "", sid, ""


def register(roles_path, role, session, now=None):
    """Set roles[role] under a lock and replace the file atomically; every other role is kept as it was."""
    os.makedirs(os.path.dirname(roles_path) or ".", exist_ok=True)
    with open(roles_path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(roles_path) as f:
                doc = json.load(f)
        except FileNotFoundError:
            doc = {}
        except (OSError, ValueError) as e:
            raise RuntimeError("roles.json is unreadable, refusing to overwrite it: %s" % e)
        roles = doc.get("roles") if isinstance(doc, dict) and isinstance(doc.get("roles"), dict) else {}
        roles[role] = {"session": session, "at": now if now is not None else time.time()}
        doc = dict(doc) if isinstance(doc, dict) else {}
        doc["roles"] = roles
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(roles_path) or ".", prefix=".roles.")
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, roles_path)


def referenced_roles(config):
    """Every role the work-owed config can route to: rule roles, kind defaults and fallback_role."""
    out = set()
    if config.get("fallback_role"):
        out.add(config["fallback_role"])
    for spec in (config.get("routing") or {}).values():
        if not isinstance(spec, dict):
            continue
        if spec.get("default"):
            out.add(spec["default"])
        out.update(r["role"] for r in spec.get("rules") or [] if isinstance(r, dict) and r.get("role"))
    return out


def unregistered(config, roles_doc):
    """Sorted roles that routing or fallback_role names but roles.json has no session for."""
    roles = (roles_doc or {}).get("roles") or {}
    have = {k for k, v in roles.items() if isinstance(v, dict) and v.get("session")}
    return sorted(referenced_roles(config) - have)


def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def main(argv=None, env=None, stdin=None):
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--role")
    p.add_argument("--session")
    p.add_argument("--title", help="session title such as 'lane: closeout (pushes and PRs)'")
    p.add_argument("--state-dir")
    p.add_argument("--check", action="store_true", help="list roles referenced by routing but not registered; exit 1 if any")
    a = p.parse_args(argv)
    sd = os.path.expanduser(a.state_dir) if a.state_dir else state_dir()
    roles_path = os.path.join(sd, "roles.json")
    if a.check:
        cfg_path = env.get("WORK_OWED_CONFIG") or os.path.join(sd, "config.json")
        missing = unregistered(load_json(cfg_path), load_json(roles_path))
        for r in missing:
            print("unregistered role: %s" % r)
        if not missing:
            print("all referenced roles are registered")
        return 1 if missing else 0
    role, sid, src = resolve(a, env, read_hook_input(stdin or sys.stdin))
    if not role:
        return 0  # an ordinary session is not a lane
    if not sid:
        print("lane-register: no session id (CLAUDE_CODE_SESSION_ID, hook input or --session)", file=sys.stderr)
        return 2
    try:
        register(roles_path, role, sid)
    except RuntimeError as e:
        print("lane-register: %s" % e, file=sys.stderr)
        return 2
    print("role %s -> session %s (from %s)" % (role, sid, src))
    return 0


if __name__ == "__main__":
    sys.exit(main())
