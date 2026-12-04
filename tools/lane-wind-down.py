#!/usr/bin/env python3
"""Plan a lane wind-down: what to stop, the stop message per lane, a resume-record skeleton, and what is still owed.

Dry run by default: it prints and writes nothing, and it cannot call harness tools (crons, monitors, messages).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import importlib.util
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.environ.get("WORK_OWED_GUARD") or os.path.join(HERE, "..", "hooks", "work-owed-guard.py")
STOP_MESSAGE = ("Wind-down: finish only the work already in your hands. Launch nothing new, start no run, open no PR. "
                "Packages not yet started stay waiting. Reply 'idle' with what you still hold when done.")


def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def guard_paths():
    """(roles.json, report.json, stale minutes, fallback role) from the guard's own config (WORK_OWED_CONFIG)."""
    spec = importlib.util.spec_from_file_location("work_owed_guard", GUARD)
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    c = g.cfg()
    return g.path("roles.json"), c["report"], c.get("report_stale_min", 40), c.get("fallback_role", "")


def owed(report, now, stale_min=40):
    """(items still owed, note) from the work-owed report; a missing or stale report is stated, never read as empty."""
    if not report:
        return [], "no work-owed report: owed work is UNKNOWN, run tools/work-owed-watch.py first"
    note = ""
    try:
        at = dt.datetime.strptime(report["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        if (now - at).total_seconds() > stale_min * 60:
            note = "report is older than %d min: refresh it before trusting the list" % stale_min
    except (KeyError, ValueError):
        note = "report has no readable time"
    return list(report.get("items") or []), note


def usage_note(rate_file, warn_at):
    """A line naming the weekly usage against the threshold, or '' when no threshold is set."""
    if warn_at is None:
        return ""
    pct = ((load_json(rate_file) if rate_file else {}).get("seven_day") or {}).get("used_percentage")
    if pct is None:
        return "weekly usage UNKNOWN (no seven_day.used_percentage in %s)" % (rate_file or "no --rate-file")
    return "weekly usage %.1f%% %s threshold %.1f%%" % (float(pct), "AT OR ABOVE" if float(pct) >= warn_at else "below", warn_at)


def plan(roles_doc, report, now, message=STOP_MESSAGE, crons=(), monitors=(), usage="", stale_min=40, fallback=""):
    """The full wind-down plan as text lines."""
    roles = {k: v for k, v in ((roles_doc or {}).get("roles") or {}).items()
             if isinstance(v, dict) and v.get("session") and k != fallback}
    items, note = owed(report, now, stale_min)
    out = ["# Wind-down plan", ""]
    if usage:
        out += [usage, ""]
    out += ["## 1. Coordinator: stop these yourself (this tool cannot call harness tools)"]
    out += ["- cancel recurring cron: %s" % c for c in crons] or ["- cancel every recurring board-tick cron (list them with your harness's cron-list tool)"]
    out += ["- stop monitor: %s" % m for m in monitors] or ["- stop every running monitor"]
    out += ["", "## 2. Stop message for each registered lane", "", message, ""]
    out += ["- %s (session %s)" % (r, s["session"]) for r, s in sorted(roles.items())] or ["- no lane is registered: nothing to message"]
    out += ["", "## 3. Still owed (work-owed report)"]
    if note:
        out.append("NOTE: %s" % note)
    for i in items:
        out.append("- %s owner=%s age=%s min: %s" % (i.get("id"), i.get("owner"), i.get("age_min"), i.get("next", "")))
    if not items and not note:
        out.append("- nothing owed")
    out += ["", "## 4. Confirm", "- every lane replied idle, or its remaining work is listed in the resume record",
            "- no run, branch or PR above is left without an owner", ""]
    return out


def resume_record(roles_doc, report, now, stale_min=40):
    """Resume-record skeleton: the parts the tool knows are filled, the parts only the coordinator knows are marked TODO."""
    items, note = owed(report, now, stale_min)
    roles = sorted(((roles_doc or {}).get("roles") or {}))
    out = ["# Resume record %s" % now.strftime("%Y-%m-%dT%H:%MZ"), "",
           "## Lanes to restart", *["- %s" % r for r in roles], "",
           "## Chain order", "TODO: the order in which waiting packages land", "",
           "## Open decisions", "TODO: each question for the user, with its default", "",
           "## Triage progress", "TODO: what was classified, what is left", "", "## Owed at wind-down"]
    if note:
        out.append("NOTE: %s" % note)
    out += ["- %s owner=%s: %s" % (i.get("id"), i.get("owner"), i.get("next", "")) for i in items] or ["- none recorded"]
    return out


def main(argv=None, now=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="print only (the default; kept so scripts can say so)")
    p.add_argument("--apply", action="store_true", help="write the resume record to --resume-file")
    p.add_argument("--resume-file", help="where --apply writes the resume record; without it the record is printed")
    p.add_argument("--cron", action="append", default=[], help="a cron the coordinator must cancel (repeatable)")
    p.add_argument("--monitor", action="append", default=[], help="a monitor the coordinator must stop (repeatable)")
    p.add_argument("--message", default=STOP_MESSAGE)
    p.add_argument("--rate-file", help="rate-limits JSON with seven_day.used_percentage")
    p.add_argument("--warn-at", type=float, help="percent of the weekly limit at which the plan says to wind down")
    a = p.parse_args(argv)
    now = now or dt.datetime.now(dt.timezone.utc)
    if a.dry_run and a.apply:
        p.error("--dry-run and --apply exclude each other")
    roles_path, report_path, stale_min, fallback = guard_paths()
    roles_doc, report = load_json(roles_path), load_json(report_path)
    usage = usage_note(os.path.expanduser(a.rate_file) if a.rate_file else "", a.warn_at)
    print("\n".join(plan(roles_doc, report, now, a.message, a.cron, a.monitor, usage, stale_min, fallback)))
    record = "\n".join(resume_record(roles_doc, report, now, stale_min)) + "\n"
    if a.apply and a.resume_file:
        with open(os.path.expanduser(a.resume_file), "w") as f:
            f.write(record)
        print("resume record written to %s" % a.resume_file)
    else:
        print("# Resume record skeleton (stdout only; nothing was written)\n")
        print(record)
    return 0


if __name__ == "__main__":
    sys.exit(main())
