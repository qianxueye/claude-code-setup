#!/usr/bin/python3
"""UserPromptSubmit hook: register this session for each `<marker>: <role>` line in the prompt with the stop guard."""
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MARKER = os.environ.get("ROLE_MARKER") or "lane-role"
LANE_START = os.path.join(os.path.expanduser("~/.claude/tools"), "lane-start.py")
GUARD = os.path.expanduser(os.environ.get("STOP_GUARD_PATH") or "") or os.path.join(HERE, "dispatch-stop-guard.py")


def roles_in(prompt):
    pat = re.compile(r"^\s*%s:\s*([a-z0-9][a-z0-9-]*)\s*$" % re.escape(MARKER), re.I)
    seen = []
    for line in prompt.splitlines():
        m = pat.match(line)
        if m and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def register(name):
    try:
        spec = importlib.util.spec_from_file_location("stop_guard_for_roles", GUARD)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return str(mod.register_role(name))
    except Exception as exc:
        print("role-autoregister: import failed (%s); running --role" % exc, file=sys.stderr)
    p = subprocess.run([sys.executable, GUARD, "--role", name], capture_output=True, text=True, timeout=20)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "exit %d" % p.returncode)
    return p.stdout.strip()


def checklist(name):
    """The role's standard start brief from lanes.json, or "" when the role has none."""
    try:
        args = ["package", "--registered"] if name == "package" else [name]
        p = subprocess.run([sys.executable, LANE_START] + args, capture_output=True, text=True, timeout=10)
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def main():
    data = json.load(sys.stdin)
    names = roles_in(data.get("prompt") or "")
    done = []
    if names and not os.path.isabs(GUARD):
        print("role-autoregister: STOP_GUARD_PATH must be absolute (got %r); nothing registered" % GUARD, file=sys.stderr)
        return
    for name in names:
        try:
            result = register(name)
        except (Exception, SystemExit) as exc:
            print("role-autoregister: %s: %s" % (name, exc), file=sys.stderr)
            continue
        if result.startswith("role "):
            done.append("registered " + result)
            brief = checklist(name)
            if brief:
                done.append("start checklist for %s:\n%s" % (name, brief))
        else:
            print("role-autoregister: %s: %s" % (name, result), file=sys.stderr)
    if done:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": "; ".join(done)}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("role-autoregister: %s" % exc, file=sys.stderr)
    sys.exit(0)
