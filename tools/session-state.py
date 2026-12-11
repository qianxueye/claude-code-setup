#!/usr/bin/python3
"""Coordinator state snapshot: capped edits of one task record and a SessionStart hook that injects it."""
import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RECORDS = os.path.join(HERE, "records.py")
ITEM = re.compile(r"^(\d+)\. ")


def cfg():
    with open(os.path.expanduser(os.environ.get("SESSION_STATE_CONFIG") or os.path.join(HERE, "session-state.json"))) as f:
        return json.load(f)


def records(args, stdin=None):
    return subprocess.run(["/usr/bin/python3", RECORDS] + args, input=stdin, capture_output=True, text=True, timeout=30)


def read_body(rid):
    r = records(["get", rid])
    if r.returncode:
        raise RuntimeError("records get failed: " + r.stderr.strip()[:200])
    return json.loads(r.stdout)["data"]["body"]


def split(body):
    """Header lines and {number: text} items; a non-item line after the first item continues the previous item."""
    head, items, last = [], {}, None
    for ln in body.rstrip("\n").split("\n"):
        m = ITEM.match(ln)
        if m:
            last = int(m.group(1))
            items[last] = ln[m.end():]
        elif last is None:
            head.append(ln)
        else:
            items[last] += "\n" + ln
    return head, items


def join(head, items):
    return "\n".join(head + ["%d. %s" % (n, items[n]) for n in sorted(items)]) + "\n"


def check(body, items, c):
    if len(body) > c["max_body_chars"]:
        return "body %d chars exceeds max_body_chars %d" % (len(body), c["max_body_chars"])
    if len(items) > c["max_items"]:
        return "%d items exceeds max_items %d" % (len(items), c["max_items"])
    for n, t in items.items():
        for i, seg in enumerate(t.split("\n")):
            size = len("%d. %s" % (n, seg)) if i == 0 else len(seg)
            if size > c["max_item_chars"]:
                return "item %d line is %d chars, exceeds max_item_chars %d" % (n, size, c["max_item_chars"])
    return ""


def store(rid, body, items, current=None):
    c = cfg()
    why = check(body, items, c)
    if why:
        print("refused: " + why, file=sys.stderr)
        return 2
    if body == current:
        print("unchanged")
        return 0
    if not os.environ.get("RECORDS_ACTOR"):
        print("refused: RECORDS_ACTOR is not set", file=sys.stderr)
        return 2
    r = records(["task-update", rid, "--body-file", "-"], stdin=body)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    return r.returncode


def role_of(sid, c):
    try:
        with open(os.path.expanduser(c["roles_file"])) as f:
            roles = json.load(f).get("roles") or {}
    except (OSError, ValueError):
        return []
    return [k for k, v in roles.items() if isinstance(v, dict) and v.get("session") == sid]


def hook():
    try:
        c = cfg()
        d = json.load(sys.stdin)
        roles = role_of(d.get("session_id"), c)
        if c["role"] in roles:
            print("Coordinator state snapshot (%s):" % c["record"])
            print(read_body(c["record"]))
        elif d.get("source") == "clear" and not roles and d.get("cwd") == c["workspace_root"]:
            print(c["clear_hint"])
    except Exception as ex:
        print("session-state hook: %s: %s" % (type(ex).__name__, str(ex)[:150]), file=sys.stderr)
    return 0


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("show", "set", "drop", "write", "hook"):
        s = sub.add_parser(name)
        if name != "hook":
            s.add_argument("--record")
        if name == "set":
            s.add_argument("n", type=int)
            s.add_argument("text")
        if name == "drop":
            s.add_argument("n", type=int)
    a = p.parse_args()
    if a.cmd == "hook":
        return hook()
    rid = a.record or cfg()["record"]
    if a.cmd == "show":
        sys.stdout.write(read_body(rid))
        return 0
    if a.cmd == "write":
        body = sys.stdin.read()
        return store(rid, body, split(body)[1], read_body(rid))
    cur = read_body(rid)
    head, items = split(cur)
    if a.cmd == "set":
        items[a.n] = a.text
    elif a.n in items:
        del items[a.n]
    else:
        print("refused: item %d absent" % a.n, file=sys.stderr)
        return 2
    return store(rid, join(head, items), items, cur)


if __name__ == "__main__":
    sys.exit(main())
