#!/usr/bin/env python3
"""Plan a lane wind-down: what to stop, the stop message per lane, a resume-record skeleton, and what is still owed.

Dry run by default: it prints and writes nothing, and it cannot call harness tools (crons, monitors, messages).
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import math
import os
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


def load_registry(path):
    """(roles dict, problem): the roles map of a readable registry, else ({}, why) so the caller says UNKNOWN."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {}, "no registry at %s" % path
    except (OSError, ValueError) as e:
        return {}, "registry unreadable (%s)" % e
    if not isinstance(doc, dict) or not isinstance(doc.get("roles"), dict):
        return {}, "registry has no roles object"
    return doc["roles"], ""


def guard_paths():
    """(roles.json, report.json, stale minutes, fallback role) from the guard's own config (WORK_OWED_CONFIG)."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("work_owed_guard", GUARD)
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    c = g.cfg()
    return g.path("roles.json"), c["report"], c.get("report_stale_min", 40), c.get("fallback_role", "")


def owed(report, now, stale_min=40):
    """(items still owed, note) from the work-owed report; a missing, stale or incomplete report is stated, never read as empty."""
    if not isinstance(report, dict) or not report:
        return [], "no work-owed report: owed work is UNKNOWN, run tools/work-owed-watch.py first"
    notes = []
    try:
        at = dt.datetime.strptime(report["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        if (now - at).total_seconds() > stale_min * 60:
            notes.append("report is older than %d min: refresh it before trusting the list" % stale_min)
    except (KeyError, ValueError, TypeError):
        notes.append("report has no readable time: owed work is UNKNOWN")
    items = [i for i in (report.get("items") or []) if isinstance(i, dict)]
    failed = [x.get("item") for x in report.get("suppressed") or []
              if isinstance(x, dict) and str(x.get("rule", "")).startswith("collector failed: its items are missing")]
    if failed:
        notes.append("collector failed (%s): owed work in that category is UNKNOWN" % ", ".join(str(f) for f in failed))
    if any(i.get("unverified") for i in items):
        notes.append("items marked unverified were carried from the previous pass")
    return items, "; ".join(notes)


def percent(value):
    """A finite percentage from a JSON value, or None."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def usage_note(rate_file, warn_at):
    """A line naming the weekly usage against the threshold, or '' when no threshold is set."""
    if warn_at is None:
        return ""
    doc = load_json(rate_file) if rate_file else {}
    doc = doc if isinstance(doc, dict) else {}
    pct = None
    for holder in (doc.get("rate_limits"), doc):
        week = holder.get("seven_day") if isinstance(holder, dict) else None
        pct = percent(week.get("used_percentage")) if isinstance(week, dict) else None
        if pct is not None:
            break
    if pct is None:
        return "weekly usage UNKNOWN (no numeric rate_limits.seven_day.used_percentage in %s)" % (rate_file or "no --rate-file")
    return "weekly usage %.1f%% %s threshold %.1f%%" % (pct, "AT OR ABOVE" if pct >= warn_at else "below", warn_at)


def recipients(roles, fallback):
    """[(sorted role names, session)] one row per session; any session that holds the fallback role is left out."""
    boss = (roles.get(fallback) or {}).get("session") if isinstance(roles.get(fallback), dict) else None
    by = {}
    for r, v in roles.items():
        if isinstance(v, dict) and isinstance(v.get("session"), str) and v["session"] and v["session"] != boss:
            by.setdefault(v["session"], []).append(r)
    return sorted((sorted(rs), sid) for sid, rs in by.items())


def unverified(roles):
    """Role names whose registry entry has no usable string session id."""
    return sorted(str(r) for r, v in roles.items() if not (isinstance(v, dict) and isinstance(v.get("session"), str) and v["session"]))


def plan(roles, problem, report, now, message=STOP_MESSAGE, crons=(), monitors=(), usage="", stale_min=40, fallback=""):
    """The full wind-down plan as text lines."""
    items, note = owed(report, now, stale_min)
    out = ["# Wind-down plan", ""]
    if usage:
        out += [usage, ""]
    out += ["## 1. Coordinator: stop these yourself (this tool cannot call harness tools)",
            "- create HOLD-DISPATCH in the dispatch guard's state dir first, so the stop hook does not ask for new dispatch; remove it on resume"]
    out += ["- cancel recurring cron: %s" % c for c in crons] or ["- cancel every recurring board-tick cron (list them with your harness's cron-list tool)"]
    out += ["- stop monitor: %s" % m for m in monitors] or ["- stop every running monitor"]
    out += ["", "## 2. Stop message for each registered lane", "", message, ""]
    if problem:
        out.append("RECIPIENTS UNKNOWN: %s. Repair the registry or message every lane by hand." % problem)
    else:
        out += ["- %s (session %s)" % (", ".join(rs), sid) for rs, sid in recipients(roles, fallback)] or ["- no lane is registered: nothing to message"]
        if unverified(roles):
            out.append("UNVERIFIED recipients (no valid session id in the registry; message by hand): %s" % ", ".join(unverified(roles)))
    out += ["", "## 3. Still owed (work-owed report)"]
    if note:
        out.append("NOTE: %s" % note)
    for i in items:
        out.append("- %s owner=%s age=%s min%s: %s" % (i.get("id"), i.get("owner"), i.get("age_min"),
                                                       " (unverified)" if i.get("unverified") else "", i.get("next", "")))
    if not items and not note:
        out.append("- nothing owed")
    out += ["", "## 4. Confirm", "- every lane replied idle, or its remaining work is listed in the resume record",
            "- no run, branch or PR above is left without an owner", "", "## 5. Archive finished lanes"]
    if problem:
        out.append("- lane list UNKNOWN (see section 2): archive each lane by hand once it reports clear")
    else:
        out += ["- %s (session %s): archive after it reports clear" % (", ".join(rs), sid) for rs, sid in recipients(roles, fallback)]
    out += ["- archive only a lane with no live work (running agent, background task, monitor, watcher, queued message); stop that first",
            "- archive_session in the desktop app, or the sidebar", ""]
    return out


def resume_record(roles, problem, report, now, stale_min=40, fallback=""):
    """Resume-record skeleton: the parts the tool knows are filled, the parts only the coordinator knows are marked TODO."""
    items, note = owed(report, now, stale_min)
    lanes = ["- %s" % ", ".join(rs) for rs, _ in recipients(roles, fallback)]
    out = ["# Resume record %s" % now.strftime("%Y-%m-%dT%H:%MZ"), "",
           "## Lanes to restart", *(lanes or ["- UNKNOWN: %s" % (problem or "no lane registered")]), "",
           "## Chain order", "TODO: the order in which waiting packages land", "",
           "## Open decisions", "TODO: each question for the user, with its default", "",
           "## Triage progress", "TODO: what was classified, what is left", "", "## Owed at wind-down"]
    if note:
        out.append("NOTE: %s" % note)
    out += ["- %s owner=%s%s: %s" % (i.get("id"), i.get("owner"), " (unverified)" if i.get("unverified") else "", i.get("next", "")) for i in items] \
        or ([] if note else ["- none recorded"])
    return out


def main(argv=None, now=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="print only (the default; kept so scripts can say so)")
    p.add_argument("--apply", action="store_true", help="write the resume record to --resume-file")
    p.add_argument("--resume-file", help="where --apply writes the resume record; without it the record is printed")
    p.add_argument("--overwrite", action="store_true", help="let --apply replace an existing resume file")
    p.add_argument("--cron", action="append", default=[], help="a cron the coordinator must cancel (repeatable)")
    p.add_argument("--monitor", action="append", default=[], help="a monitor the coordinator must stop (repeatable)")
    p.add_argument("--message", default=STOP_MESSAGE)
    p.add_argument("--rate-file", help="rate-limits JSON with rate_limits.seven_day.used_percentage")
    p.add_argument("--warn-at", type=float, help="percent of the weekly limit at which the plan says to wind down")
    a = p.parse_args(argv)
    now = now or dt.datetime.now(dt.timezone.utc)
    if a.dry_run and a.apply:
        p.error("--dry-run and --apply exclude each other")
    roles_path, report_path, stale_min, fallback = guard_paths()
    roles, problem = load_registry(roles_path)
    report = load_json(report_path)
    usage = usage_note(os.path.expanduser(a.rate_file) if a.rate_file else "", a.warn_at)
    print("\n".join(plan(roles, problem, report, now, a.message, a.cron, a.monitor, usage, stale_min, fallback)))
    record = "\n".join(resume_record(roles, problem, report, now, stale_min, fallback)) + "\n"
    if a.apply and a.resume_file:
        target = os.path.expanduser(a.resume_file)
        tmp = "%s.tmp.%d" % (target, os.getpid())
        try:
            with open(tmp if a.overwrite else target, "w" if a.overwrite else "x") as f:
                f.write(record)
            if a.overwrite:
                os.replace(tmp, target)
        except FileExistsError:
            print("resume file exists, not replaced (use --overwrite): %s" % a.resume_file, file=sys.stderr)
            return 2
        except OSError as exc:
            if a.overwrite and os.path.exists(tmp):
                os.remove(tmp)
            print("resume record not written (%s); %s is unchanged" % (exc, a.resume_file), file=sys.stderr)
            return 2
        print("resume record written to %s" % a.resume_file)
    else:
        print("# Resume record skeleton (stdout only; nothing was written)\n")
        print(record)
    return 0


if __name__ == "__main__":
    sys.exit(main())
