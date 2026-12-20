#!/usr/bin/env python3
"""Write one report per project in the projects file: free executor slots, rdispatch dispatches waiting, ready queue items.

Run it on the same timer as the watch (every 5 to 15 minutes); hooks/dispatch-stop-guard.py reads the reports.
Usage: project-slots.py [--project KEY] [--print]; exit 1 when a report records a failure. Design: README section "按项目的派工检查".
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

HOME = os.path.expanduser("~")
TOOLS = os.environ.get("PROJECT_SLOTS_TOOLS") or HOME + "/.claude/tools"
STATE_DIR = os.environ.get("DISPATCH_GUARD_STATE_DIR") or HOME + "/.claude/dispatch-guard"
PROJECTS_JSON = os.environ.get("DISPATCH_GUARD_PROJECTS") or STATE_DIR + "/projects.json"
RDISPATCH_CONFIG = os.environ.get("RDISPATCH_CONFIG") or ""
LINE = re.compile(r"^(\S+)\. \[([^\]]*)\]")
STALE_RUN_H = 6  # plain configuration: a run still listed as running after this long is a dead row, not a busy slot
LOCAL_MAX = 3  # plain configuration: default cap of runs on this machine
SOURCES = ("hosts", "local", "rdispatch")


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


def _rdispatch():
    """Load rdispatch.py from TOOLS by path and return it with its config."""
    spec = importlib.util.spec_from_file_location("project_slots_rdispatch", os.path.join(TOOLS, "rdispatch.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cfg = module.load_config(RDISPATCH_CONFIG or os.environ.get("RDISPATCH_CONFIG") or module.CONFIG_PATH)
    return module, cfg


def status_snapshot():
    out = subprocess.run([sys.executable, os.path.join(TOOLS, "local-agents-run.py"), "status", "--json"],
                         capture_output=True, text=True, timeout=120)
    return json.loads(out.stdout)


def runs(snap=None):
    snap = snap if snap is not None else status_snapshot()
    return [r for r in snap.get("runs", []) if ".prev-" not in (r.get("task") or "")]


def live(r):
    return r.get("state") in ("setup", "running") and (r.get("elapsed_s") or 0) <= STALE_RUN_H * 3600


def hosts():
    h = _json(os.environ.get("LOCAL_AGENTS_RUN_HOSTS_FILE") or TOOLS + "/local-agents-run.hosts.json", {})
    return h.get("hosts", h) if isinstance(h, dict) else {}


def free_hosts(cur, flag, local_max, host_rows=None):
    """max_runs per enabled node (host flag filter) plus local cap, minus live runs and foreign codex; non-ok hosts skipped."""
    config = hosts()
    rows = {h.get("name"): h for h in (host_rows if host_rows is not None else status_snapshot().get("hosts") or [])
            if isinstance(h, dict)}
    cap = {}
    for n, h in config.items():
        if n == "local" or not isinstance(h, dict) or not h.get("enabled", True) or (flag and h.get(flag, True) is False):
            continue
        cap[n] = int(h.get("max_runs", 2))
    cap["local"] = local_max
    busy = {}
    for r in cur:
        if live(r):
            busy[r.get("host") or "local"] = busy.get(r.get("host") or "local", 0) + 1
    out = {}
    for n, c in cap.items():
        if n == "local":
            free = c - busy.get(n, 0)
        else:
            row = rows.get(n) or {}
            if row.get("state") != "ok":
                continue
            free = c - busy.get(n, 0) - len(row.get("other_codex") or [])
        if free > 0:
            out[n] = free
    return out


def report_path(key, p):
    """The project's report path: p["report"] when it is a non-empty string, else the default under STATE_DIR."""
    r = p.get("report") if isinstance(p, dict) else None
    return os.path.expanduser(r) if isinstance(r, str) and r else STATE_DIR + "/report.%s.json" % key


def free_rdispatch(repos):
    """Free rdispatch slots per node and provider from rdispatch's dispatcher; probe failures are recorded, never written."""
    mod, cfg = _rdispatch()
    d = mod.make_dispatcher(cfg)
    failures = []
    base = d.health

    class ProbeHealth(mod.Health):
        def __init__(self, provider):
            super().__init__(base.path, base.lim, base.clock)
            self.provider = provider
            self.probed = set()
            self.failed = set()

        def cooling(self, node):
            if node in self.probed:
                return "probed for another repo"
            why = super().cooling(node)
            if not why:
                self.probed.add(node)
            return why

        def fail(self, node, kind, detail):
            self.probed.add(node)
            self.failed.add(node)
            failures.append((node, self.provider, kind))

        def ok(self, node):
            return None

    d.health = ProbeHealth("")
    healths = {}
    for name, prov in d.providers.items():
        healths[name] = ProbeHealth(name)
        prov.health = healths[name]

    def models_of(name):
        models = set()
        for lv in (cfg.get("levels") or {}).values():
            for e in (lv.get("entries") or ()):
                if isinstance(e, dict) and e.get("provider") == name and isinstance(e.get("model"), str):
                    models.add(e["model"])
            share = lv.get("share")
            if isinstance(share, dict) and share.get("provider") == name and isinstance(share.get("model"), str):
                models.add(share["model"])
        return models

    now, out, counted, thread_errors = time.time(), {}, [], []
    prev_hook = threading.excepthook

    def record_exception(args):
        thread_errors.append((args.exc_type or type(args.exc_value)).__name__)

    threading.excepthook = record_exception
    try:
        for name, prov in d.providers.items():
            pc = (cfg.get("providers") or {}).get(name) or {}
            if not isinstance(pc, dict) or pc.get("tunnel"):
                continue
            models = sorted(models_of(name))
            if not any(prov.available(m, now)[0] for m in models):
                continue
            ph = healths[name]
            counted.append(ph)
            for repo in repos:
                for node, n in prov.nodes(repo):
                    ph.probed.add(node)
                    key = "%s/%s" % (node, name)
                    out.setdefault(key, n)
    finally:
        threading.excepthook = prev_hook
    if thread_errors:
        raise RuntimeError("probe thread %s" % thread_errors[0])
    all_failed = any(h.probed for h in counted) and all(h.probed <= h.failed for h in counted)
    return out, failures, not all_failed


def rdispatch_waiting(cur):
    """rdispatch dispatches of any project with a live dispatcher and no live attempt run yet."""
    _mod, cfg = _rdispatch()
    root = os.environ.get("DISPATCH_GUARD_RDISPATCH_RUNS") or os.path.join(cfg["state_dir"], "runs")
    tasks, n = {(r.get("repo") or "", r.get("task") or "") for r in cur if live(r)}, 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for d in names:
        st = _json(os.path.join(root, d, "state.json"), {}) or {}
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


def _validate(p):
    """Raise ValueError when a project entry has an invalid configuration type or value."""
    if not isinstance(p, dict):
        raise ValueError("project entry must be an object")
    repos = p.get("repos")
    if not isinstance(repos, list) or not repos or not all(isinstance(r, str) and r for r in repos):
        raise ValueError("repos must be a non-empty list of strings")
    slots = p.get("slots", {})
    if not isinstance(slots, dict):
        raise ValueError("slots must be an object")
    sources = slots.get("sources", [])
    if not isinstance(sources, list) or not all(isinstance(s, str) and s in SOURCES for s in sources):
        raise ValueError("slots.sources must be a list of known source names")
    if "hosts" in sources and "rdispatch" in sources:
        raise ValueError("slots.sources cannot contain both hosts and rdispatch")
    if "local_max" in slots:
        lm = slots["local_max"]
        if not isinstance(lm, int) or isinstance(lm, bool) or lm < 0:
            raise ValueError("slots.local_max must be a non-negative int")
    if "report" in p and not isinstance(p["report"], str):
        raise ValueError("report must be a string")
    if "queue_file" in p and not isinstance(p["queue_file"], str):
        raise ValueError("queue_file must be a string")
    if "queue_cmd" in p and (not isinstance(p["queue_cmd"], list) or not all(isinstance(a, str) for a in p["queue_cmd"])):
        raise ValueError("queue_cmd must be a list of strings")


def project_report(key, p, cur, now, host_rows=None):
    failed, free, waiting, ready, probe_failures = [], {}, 0, [], []
    try:
        _validate(p)
        slots = p.get("slots") or {"sources": ["hosts"]}
        sources = slots.get("sources") or []
        local_max = slots.get("local_max", LOCAL_MAX)
        try:
            if "hosts" in sources:
                free.update(free_hosts(cur, slots.get("host_flag"), local_max, host_rows))
            if "local" in sources:
                n = local_max - sum(1 for r in cur if live(r) and (r.get("host") or "local") == "local")
                if n > 0:
                    free["local"] = n
            if "rdispatch" in sources:
                rfree, probe_failures, probes_ok = free_rdispatch(p["repos"])
                free.update(rfree)
                if not probes_ok:
                    failed.append("probes: every probed node failed")
                waiting = rdispatch_waiting(cur)
        except (Exception, SystemExit) as e:  # noqa: BLE001 - one source failure marks the report unusable
            failed.append("slots: %s" % _failure(e))
        try:
            mark = p.get("ready_mark") or "next"
            ready = [m.group(1) for line in queue_text(p).split("\n") if (m := LINE.match(line)) and m.group(2) == mark]
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            failed.append("queue: %s" % _failure(e))
    except (Exception, SystemExit) as e:  # noqa: BLE001 - an invalid entry still gets its unusable report
        failed, free, waiting, ready, probe_failures = [_failure(e)], {}, 0, [], []
    doc = {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "project": key, "free": free, "rdispatch_waiting": waiting,
           "next": len(ready), "next_ids": ready[:30], "probe_failures": probe_failures, "failed": failed,
           "usable": not failed}  # false: the guard treats it as unreadable
    path = report_path(key, p)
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
    snap = status_snapshot()
    cur, now = runs(snap), dt.datetime.now(dt.timezone.utc)
    host_rows = snap.get("hosts") or []
    known = set()
    for p in cfg["projects"].values():
        try:
            _validate(p)
        except Exception:
            continue
        known.update(p["repos"])
    for repo in sorted({r.get("repo") or "?" for r in cur} - known):
        print("[%s] not configured in %s: its runs are covered by no per-project check" % (repo, PROJECTS_JSON))
    rc = 0
    for key, p in sorted(cfg["projects"].items()):
        if only and key != only:
            continue
        try:
            doc = project_report(key, p, cur, now, host_rows)
        except (Exception, SystemExit) as e:  # noqa: BLE001 - one bad entry must not stop the other projects' reports
            print("[%s] report not written: %s" % (key, _failure(e)))
            rc = 1
            continue
        if not doc["usable"]:
            rc = 1
        if "--print" in sys.argv or doc["failed"]:
            print("[%s] free %s, rdispatch waiting %d, ready %d%s" % (key, doc["free"], doc["rdispatch_waiting"], doc["next"],
                                                                  "; failed: " + "; ".join(doc["failed"]) if doc["failed"] else ""))
    return rc


if __name__ == "__main__":
    sys.exit(main())
