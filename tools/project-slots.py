#!/usr/bin/env python3
"""Write one report per project in the projects file: free executor slots, rdispatch dispatches waiting, ready queue items.

Run it on the same timer as the watch (every 5 to 15 minutes); hooks/dispatch-stop-guard.py reads the reports.
Usage: project-slots.py [--project KEY] [--print]; exit 1 when a report records a failure. Design: README section "按项目的派工检查".
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HOME = os.path.expanduser("~")
TOOLS = os.environ.get("PROJECT_SLOTS_TOOLS") or HOME + "/.claude/tools"
STATE_DIR = os.environ.get("DISPATCH_GUARD_STATE_DIR") or HOME + "/.claude/dispatch-guard"
PROJECTS_JSON = os.environ.get("DISPATCH_GUARD_PROJECTS") or STATE_DIR + "/projects.json"
RDISPATCH_RUNS = os.environ.get("DISPATCH_GUARD_RDISPATCH_RUNS") or TOOLS + "/remote-dispatch/runs"
LINE = re.compile(r"^(\S+)\. \[([^\]]*)\]")
STALE_RUN_H = 6  # plain configuration: a run still listed as running after this long is a dead row, not a busy slot
LOCAL_MAX = 3  # plain configuration: default cap of runs on this machine
LOAD_FRACTION = 0.8  # same meaning as rdispatch.py LOAD_FRACTION


def _json(path, default):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _failure(e):
    """A failure category without command arguments, file contents or other values that could hold a secret."""
    if isinstance(e, subprocess.TimeoutExpired):
        return "timed out after %ss" % e.timeout
    if isinstance(e, subprocess.CalledProcessError):
        return "exit status %s" % e.returncode
    if isinstance(e, OSError):
        return "%s (errno %s)" % (type(e).__name__, e.errno)
    return type(e).__name__


def _rdispatch_providers():
    """rdispatch.json providers over its defaults; a missing file means the defaults, an unreadable one raises like rdispatch.py."""
    path = os.environ.get("RDISPATCH_CONFIG") or TOOLS + "/rdispatch.json"
    try:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        user = {}
    if not isinstance(user, dict):
        raise ValueError("rdispatch config is not an object")
    return dict({"codex": {"nodes": []}}, **(user.get("providers") or {}))  # rdispatch.py DEFAULT_CONFIG providers


def runs():
    out = subprocess.run([sys.executable, os.path.join(TOOLS, "local-agents-run.py"), "status", "--json"],
                         capture_output=True, text=True, timeout=120)
    return [r for r in json.loads(out.stdout).get("runs", []) if ".prev-" not in (r.get("task") or "")]


def live(r):
    return r.get("state") in ("setup", "running") and (r.get("elapsed_s") or 0) <= STALE_RUN_H * 3600


def slot_class(r):
    """local-agents-run run_slot_class of a status row: codex, else the pi provider (the model's '<provider>/' prefix)."""
    model = str(r.get("model") or "")
    return "codex" if (r.get("engine") or ("pi" if "/" in model else "codex")) == "codex" else model.split("/", 1)[0]


def in_peak(now_ts, peak):
    """rdispatch.py in_peak."""
    t = dt.datetime.fromtimestamp(now_ts, dt.timezone.utc)
    if t.weekday() not in (peak.get("weekdays") or []):
        return False
    mins = t.hour * 60 + t.minute
    return any(int(a[:2]) * 60 + int(a[3:5]) <= mins < int(b[:2]) * 60 + int(b[3:5]) for a, b in (x.split("-") for x in peak.get("ranges") or []))


def hosts():
    h = _json(os.environ.get("LOCAL_AGENTS_RUN_HOSTS_FILE") or TOOLS + "/local-agents-run.hosts.json", {})
    return h.get("hosts", h) if isinstance(h, dict) else {}


def free_hosts(cur, flag, local_max):
    """max_runs per enabled node (host flag filter) plus the local cap, minus live runs of any class."""
    cap = {n: int(h.get("max_runs", 2)) for n, h in hosts().items() if isinstance(h, dict) and h.get("enabled", True)
           and (not flag or h.get(flag, True) is not False)}
    cap["local"] = local_max
    busy = {}
    for r in cur:
        if live(r):
            busy[r.get("host") or "local"] = busy.get(r.get("host") or "local", 0) + 1
    return {n: c - busy.get(n, 0) for n, c in cap.items() if c - busy.get(n, 0) > 0}


def free_rdispatch(cur, repos):
    """Free slots per node and slot class as rdispatch.py providers count them; providers behind a tunnel are left out."""
    provs = _rdispatch_providers()
    hs, now_ts, busy = hosts(), time.time(), {}
    for r in cur:
        if live(r):
            k = (r.get("host") or "local", slot_class(r))
            busy[k] = busy.get(k, 0) + 1
    out = {}
    for name, pc in provs.items():
        if not isinstance(pc, dict) or pc.get("tunnel") or (name != "codex" and not pc.get("enabled")):
            continue
        if name != "codex" and (in_peak(now_ts, pc.get("peak_utc") or {}) or pc.get("only_in_peak_of") and not in_peak(
                now_ts, (provs.get(pc["only_in_peak_of"]) or {}).get("peak_utc") or {})):
            continue
        flags = {(pc.get("host_flag_by_repo") or {}).get(r) for r in repos} or {None}
        for node in pc.get("nodes") or sorted(hs):  # an empty list allows every eligible host, as in CodexProvider.nodes
            h = hs.get(node)
            if not isinstance(h, dict) or not h.get("enabled", True) or h.get("reverted") or h.get("cloud") or h.get("local_shell"):
                continue
            if not any(not f or h.get(f) for f in flags) or (name != "codex" and not h.get("pi")):
                continue
            rng = (pc.get("node_slots") or {}).get(node)
            cap = int(rng[1] if os.getloadavg()[0] < LOAD_FRACTION * (os.cpu_count() or 1) else rng[0]) if rng else \
                int(pc.get("slots_per_node") or h.get("max_runs", 2)) if name != "codex" else int(h.get("max_runs", 2))
            if cap - busy.get((node, name), 0) > 0:
                out["%s/%s" % (node, name)] = cap - busy.get((node, name), 0)
    return out


def rdispatch_waiting(cur):
    """rdispatch dispatches of any project with a live dispatcher and no live attempt run yet."""
    tasks, n = {(r.get("repo") or "", r.get("task") or "") for r in cur if live(r)}, 0
    try:
        names = os.listdir(RDISPATCH_RUNS)
    except OSError:
        return 0
    for d in names:
        st = _json(os.path.join(RDISPATCH_RUNS, d, "state.json"), {}) or {}
        task = st.get("task") or ""
        if st.get("status") != "running" or not task:
            continue
        try:
            os.kill(int(st["pid"]), 0)
        except PermissionError:
            pass
        except (KeyError, TypeError, ValueError, OSError):
            continue
        repo = (st.get("spec") or {}).get("repo") or ""
        n += not any(rp == repo and re.match(re.escape(task) + r"-a\d+$", t) for rp, t in tasks)
    return n


def queue_text(p):
    """Queue lines from queue_cmd (argv; stdout is the text, or JSON with data.body) or queue_file."""
    if p.get("queue_cmd"):
        out = subprocess.run([os.path.expanduser(a) for a in p["queue_cmd"]], capture_output=True, text=True, timeout=60, check=True).stdout
        try:
            d = json.loads(out)
            return (d.get("body") or (d.get("data") or {}).get("body") or "") if isinstance(d, dict) else out
        except ValueError:
            return out
    if p.get("queue_file"):
        with open(os.path.expanduser(p["queue_file"]), encoding="utf-8") as f:
            return f.read()
    return ""


def project_report(key, p, cur, now):
    slots, failed = p.get("slots") or {"sources": ["hosts"]}, []
    free = {}
    if {"hosts", "rdispatch"} <= set(slots.get("sources") or ()):
        failed.append("slot sources hosts and rdispatch count the same nodes; keep one")
    waiting = 0
    try:
        for src in slots.get("sources") or ():
            if src == "hosts":
                free.update(free_hosts(cur, slots.get("host_flag"), int(slots.get("local_max", LOCAL_MAX))))
            elif src == "local":
                n = int(slots.get("local_max", LOCAL_MAX)) - sum(1 for r in cur if live(r) and (r.get("host") or "local") == "local")
                if n > 0:
                    free["local"] = n
            elif src == "rdispatch":
                free.update(free_rdispatch(cur, list(p.get("repos") or ())))
            else:
                failed.append("unknown slot source %s" % src)
        waiting = rdispatch_waiting(cur) if "rdispatch" in (slots.get("sources") or ()) else 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        failed.append("slots: %s" % _failure(e))
    try:
        mark = p.get("ready_mark") or "next"
        ready = [m.group(1) for line in queue_text(p).split("\n") if (m := LINE.match(line)) and m.group(2) == mark]
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        failed.append("queue: %s" % _failure(e))
        ready = []
    doc = {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "project": key, "free": free, "rdispatch_waiting": waiting,
           "next": len(ready), "next_ids": ready[:30], "failed": failed, "usable": not failed}  # false: the guard treats it as unreadable
    path = os.path.expanduser(p.get("report") or STATE_DIR + "/report.%s.json" % key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return doc


def main():
    cfg = _json(PROJECTS_JSON, None)
    if not isinstance(cfg, dict) or not cfg.get("projects"):
        print("projects file %s missing, unreadable or empty: no per-project report written" % PROJECTS_JSON)
        return 2
    only = sys.argv[sys.argv.index("--project") + 1] if "--project" in sys.argv[:-1] else None
    if only and only not in cfg["projects"]:
        print("[%s] not configured in %s" % (only, PROJECTS_JSON))
        return 2
    cur, now = runs(), dt.datetime.now(dt.timezone.utc)
    known = {r for p in cfg["projects"].values() if isinstance(p, dict) for r in p.get("repos") or ()}
    for repo in sorted({r.get("repo") or "?" for r in cur} - known):
        print("[%s] not configured in %s: its runs are covered by no per-project check" % (repo, PROJECTS_JSON))
    rc = 0
    for key, p in sorted(cfg["projects"].items()):
        if not isinstance(p, dict) or (only and key != only):
            continue
        try:
            doc = project_report(key, p, cur, now)
        except Exception as e:  # noqa: BLE001 - one bad entry must not stop the other projects' reports
            print("[%s] report not written: %s" % (key, _failure(e)))
            rc = 1
            continue
        rc = rc or (1 if doc["failed"] else 0)
        if "--print" in sys.argv or doc["failed"]:
            print("[%s] free %s, rdispatch waiting %d, ready %d%s" % (key, doc["free"], doc["rdispatch_waiting"], doc["next"],
                                                                  "; failed: " + "; ".join(doc["failed"]) if doc["failed"] else ""))
    return rc


if __name__ == "__main__":
    sys.exit(main())
