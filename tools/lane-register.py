#!/usr/bin/env python3
"""Register the calling Claude session as the holder of a lane role in the project's roles.json.

Run from a SessionStart hook. Design: docs/lanes.md.
"""
from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import re
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.environ.get("WORK_OWED_GUARD") or os.path.join(HERE, "..", "hooks", "work-owed-guard.py")
TITLE = re.compile(r"(?<![A-Za-z0-9_])lane:\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", re.I)


def guard():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("work_owed_guard", GUARD)
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    return g


def guard_cfg():
    """The stop guard's own config (paths, routing, fallback_role with its defaults), read through the guard module."""
    return guard().cfg()


def state_dir():
    """Directory holding roles.json: LANE_STATE_DIR, else the guard config's state_dir."""
    if os.environ.get("LANE_STATE_DIR"):
        return os.path.expanduser(os.environ["LANE_STATE_DIR"])
    return guard_cfg()["state_dir"]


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
    """(role, session id, source of the role); the explicit flag wins, then env, then the title (read only when needed)."""
    sid = args.session or hook.get("session_id") or env.get("CLAUDE_CODE_SESSION_ID", "")
    for src, val in (("--role", args.role), ("LANE_ROLE", env.get("LANE_ROLE", ""))):
        if val:
            return val.strip(), sid, src
    title = args.title or env.get("LANE_SESSION_TITLE") or title_from_transcript(hook.get("transcript_path")) or ""
    role = role_from_title(title)
    return (role, sid, "title") if role else ("", sid, "")


def register(roles_path, role, session, now=None, socket=""):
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
        if not isinstance(doc, dict) or not isinstance(doc.get("roles", {}), dict):
            raise RuntimeError("roles.json is not a registry object with a roles map, refusing to overwrite it")
        roles = doc.setdefault("roles", {})
        old = roles.get(role)
        roles[role] = {"session": session, "at": now if now is not None else time.time()}
        if not socket and isinstance(old, dict) and old.get("session") == session:
            socket = old.get("socket") or ""  # the same session keeps the socket it saved earlier
        if socket:
            roles[role]["socket"] = socket
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(roles_path) or ".", prefix=".roles.")
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, roles_path)


def referenced_roles(config, extra=()):
    """Every role the work-owed config can route to: rule roles, kind defaults, fallback_role and extra."""
    out = {r for r in extra if r}
    if config.get("fallback_role"):
        out.add(config["fallback_role"])
    for spec in (config.get("routing") or {}).values():
        if not isinstance(spec, dict):
            continue
        if spec.get("default"):
            out.add(spec["default"])
        out.update(r["role"] for r in spec.get("rules") or [] if isinstance(r, dict) and r.get("role"))
    return out


def unregistered(config, roles_doc, extra=()):
    """Sorted roles that routing, fallback_role or extra names but roles.json has no session for."""
    roles = (roles_doc or {}).get("roles") or {}
    have = {k for k, v in roles.items() if isinstance(v, dict) and v.get("session")}
    return sorted(referenced_roles(config, extra) - have)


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
    p.add_argument("--title", help="session title such as 'lane: supervisor (queue monitors)'")
    p.add_argument("--state-dir")
    p.add_argument("--check", action="store_true", help="list roles referenced by routing, fallback_role or an explicit routine_role but not registered; exit 1 if any")
    a = p.parse_args(argv)
    if a.check:
        sd = os.path.expanduser(a.state_dir) if a.state_dir else state_dir()
        roles_path = os.path.join(sd, "roles.json")
        g = guard()
        raw = load_json(g.config_path())  # routine_role counts only when set explicitly; the default may stay unregistered
        missing = unregistered(g.cfg(), load_json(roles_path), [raw.get("routine_role")] if isinstance(raw, dict) else [])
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
    sd = os.path.expanduser(a.state_dir) if a.state_dir else state_dir()
    try:
        own = sid == env.get("CLAUDE_CODE_SESSION_ID")  # the inbox socket belongs to the calling session only
        register(os.path.join(sd, "roles.json"), role, sid, socket=env.get("CLAUDE_CODE_MESSAGING_SOCKET", "") if own else "")
    except RuntimeError as e:
        print("lane-register: %s" % e, file=sys.stderr)
        return 2
    print("role %s -> session %s (from %s)" % (role, sid, src))
    return 0


if __name__ == "__main__":
    sys.exit(main())
