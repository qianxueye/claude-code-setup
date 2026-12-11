#!/usr/bin/env python3
"""Per-host FIFO queue of local-agents-run launches; args are stored as a JSON list and run without a shell.

POLL_S and MAX_AGE_S are plain configuration (env CODEX_QUEUE_POLL_S, CODEX_QUEUE_MAX_AGE_S).
"""
import argparse
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import time
import uuid

DIR = os.environ.get("CODEX_QUEUE_DIR") or os.path.expanduser("~/.claude/state/codex-queue")
CL = os.environ.get("CODEX_QUEUE_CL") or os.path.expanduser("~/.claude/tools/local-agents-run.py")
POLL_S = float(os.environ.get("CODEX_QUEUE_POLL_S", "30"))
MAX_AGE_S = float(os.environ.get("CODEX_QUEUE_MAX_AGE_S", str(6 * 3600)))
NO_SLOT = ("Codex runs active on", "is at or above its")  # local-agents-run wait_for_free_slot / wait_for_host_load die text


def _path(host, ext):
    os.makedirs(DIR, exist_ok=True)
    return os.path.join(DIR, host + ext)


@contextlib.contextmanager
def _lock(path, block=True):
    fh = open(path, "a")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
    except OSError:
        fh.close()
        yield False
        return
    try:
        yield True
    finally:
        fh.close()


def _read(host):
    try:
        with open(_path(host, ".jsonl")) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]
    except FileNotFoundError:
        return []


def _update(host, fn):
    """Apply fn(entries) under the queue lock and rewrite the file; return fn's result."""
    with _lock(_path(host, ".jsonl.lock")):
        entries = _read(host)
        out = fn(entries)
        tmp = _path(host, ".jsonl.tmp")
        with open(tmp, "w") as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in entries))
        os.replace(tmp, _path(host, ".jsonl"))
        return out


def _set(host, eid, **kv):
    def fn(entries):
        for e in entries:
            if e["id"] == eid and e["state"] == "queued":
                e.update(kv)
                return True
        return False
    return _update(host, fn)


def _next(host):
    """Oldest queued entry; entries past MAX_AGE_S become expired on the way."""
    def fn(entries):
        pick = None
        for e in entries:
            if e["state"] != "queued":
                continue
            if time.time() - e["submitted_at"] > MAX_AGE_S:
                e["state"] = "expired"
            elif pick is None:
                pick = dict(e)
        return pick
    return _update(host, fn)


def drain_once(host):
    """Run queued entries oldest first until none is queued; return False when another drainer holds the host."""
    with _lock(_path(host, ".drain.lock"), block=False) as got:
        if not got:
            return False
        while True:
            e = _next(host)
            if e is None:
                return True
            p = subprocess.run([sys.executable, CL, "run", "--host", host] + e["args"], capture_output=True, text=True)
            if p.returncode == 0:
                _set(host, e["id"], state="launched")
            elif any(m in p.stderr + p.stdout for m in NO_SLOT):
                time.sleep(POLL_S)
            else:
                last = (p.stderr.strip().splitlines() or [("exit %d" % p.returncode)])[-1]
                _set(host, e["id"], state="failed", error=last)


def cmd_drain(a):
    while drain_once(a.host) and any(e["state"] == "queued" for e in _read(a.host)):
        pass


def enqueue(host, name, args):
    entry = {"id": uuid.uuid4().hex[:8], "host": host, "name": name, "args": args, "submitted_at": time.time(), "state": "queued"}
    _update(host, lambda es: es.append(entry))
    return entry


def _spawn(host):
    with _lock(_path(host, ".drain.lock"), block=False) as free:
        pass  # held only to probe; released before the drainer starts
    if free:
        with open(_path(host, ".log"), "a") as log:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "drain", "--host", host], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True)


def cmd_submit(a):
    print(enqueue(a.host, a.name or "", a.args[1:] if a.args[:1] == ["--"] else a.args)["id"])
    _spawn(a.host)


def cmd_list(a):
    hosts = [a.host] if a.host else sorted(f[:-6] for f in os.listdir(DIR) if f.endswith(".jsonl")) if os.path.isdir(DIR) else []
    for h in hosts:
        for e in _read(h):
            print("%s\t%s\t%s\t%s\t%ds" % (e["id"], e["host"], e["name"], e["state"], time.time() - e["submitted_at"]))


def cmd_drop(a):
    hosts = sorted(f[:-6] for f in os.listdir(DIR) if f.endswith(".jsonl")) if os.path.isdir(DIR) else []
    for h in hosts:
        if _set(h, a.id, state="dropped"):
            print("dropped %s" % a.id)
            return
    sys.exit("error: no queued entry %s" % a.id)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit")
    s.add_argument("--host", required=True)
    s.add_argument("--name")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s.set_defaults(fn=cmd_submit)
    d = sub.add_parser("drain")
    d.add_argument("--host", required=True)
    d.set_defaults(fn=cmd_drain)
    l = sub.add_parser("list")
    l.add_argument("--host")
    l.set_defaults(fn=cmd_list)
    r = sub.add_parser("drop")
    r.add_argument("id")
    r.set_defaults(fn=cmd_drop)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
