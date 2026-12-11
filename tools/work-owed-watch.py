#!/usr/bin/env python3
"""Producer of the work-owed report: collect overdue items from a work source, give each one owner, track age and escalations.

Run it on a timer (every 5 to 15 minutes). The report is read by hooks/work-owed-guard.py. Design: README section "欠账 Stop 守卫".
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.environ.get("WORK_OWED_GUARD") or os.path.join(HERE, "..", "hooks", "work-owed-guard.py")
LAST_SOURCE = {"run": "run ended", "branch": "last commit", "leftover": "last commit"}
_GUARD, _SUP = [], []


def guard():
    """The gate module, loaded once; its owner_of is the only routing decision."""
    if not _GUARD:
        spec = importlib.util.spec_from_file_location("work_owed_guard", GUARD)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _GUARD.append(mod)
    return _GUARD[0]


def suppress(rule, item):
    """Record a rule that hid an item from the gate; the report lists every one under "suppressed"."""
    _SUP.append({"rule": rule, "item": str(item)})


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_items(raw):
    """Every overdue item with exactly one owner (the gate's owner_of); a leftover repeating an item is dropped.

    The owner a source suggests (owner_hint) is only a routing input, never the answer."""
    taken = {i["branch"] for i in raw if i.get("branch") and i["kind"] != "leftover"}
    taken |= {"pr:%s" % i["pr"] for i in raw if i.get("pr") and i["kind"] != "leftover"}
    items = []
    for i in raw:
        if i["kind"] == "leftover" and ((i.get("branch") and i["branch"] in taken) or (i.get("pr") and "pr:%s" % i["pr"] in taken)):
            suppress("same work as an existing item", i["id"])
            continue
        items.append(dict(i))
    for i in items:
        i["owner"] = guard().owner_of(i)
    return items


def stamp_seen(st, items, now, healthy, forget=True):
    """Stamp first-seen time, age since first seen, hand-off count, refusals and last move on each item.

    An item absent and unsuppressed for seen_keep_min is forgotten, never in a pass where a collector failed."""
    seen, ts, g = st.setdefault("item_seen", {}), now.timestamp(), guard()
    for i in items:
        e = seen.get(i["id"]) or {"first": ts, "handoffs": 0}
        if e.get("owner") and e["owner"] != i["owner"]:
            e["handoffs"] = e.get("handoffs", 0) + 1
        e.update(last=ts, owner=i["owner"])
        seen[i["id"]] = e
        gate = g._load(g.item_state_path(i["id"]), {}) or {}
        i.update(first_seen=_iso(e["first"]), age_min=int((ts - e["first"]) / 60), handoffs=e["handoffs"],
                 refusals=int(gate.get("refusals") or 0),
                 last_move=(_iso(ts - i["minutes"] * 60) + " (%s)" % (i.get("last") or LAST_SOURCE.get(i["kind"], "item listed"))
                            if isinstance(i.get("minutes"), (int, float)) else None))
    hidden = {s["item"] for s in _SUP}
    for k in [k for k in seen if k in hidden or k.split(":", 1)[-1] in hidden]:
        seen[k]["last"] = ts  # a hidden item still exists: it keeps its first-seen time, refusals and escalation
    if healthy and forget:
        for k in [k for k, e in seen.items() if ts - e.get("last", 0) > g.cfg()["seen_keep_min"] * 60]:
            del seen[k]
            try:
                os.unlink(g.item_state_path(k))
            except OSError:
                pass


def escalations(st, items, healthy=True):
    """Escalated items (a refused head met again, or a cap that ended a stop) that have not moved: id, owner, first seen, refusals, last move.

    An escalated item missing from this pass is listed only when a collector failed; hidden or moved, it is not still unmoved."""
    g, by_id, out = guard(), {i["id"]: i for i in items}, []
    for k, e in sorted((st.get("item_seen") or {}).items()):
        gate = g._load(g.item_state_path(k), {}) or {}
        if not gate.get("escalated_at") or (k not in by_id and healthy):
            continue
        i = by_id.get(k) or {}
        if i and gate.get("escalated_head") and g._head_key(i) != gate["escalated_head"]:
            continue  # a new head has not earned the escalation of the old one
        out.append({"id": k, "owner": i.get("owner") or e.get("owner"), "first_seen": _iso(e["first"]),
                    "refusals": int(gate.get("refusals") or 0), "last_move": i.get("last_move"),
                    "escalated_at": _iso(gate["escalated_at"]), "listed_now": k in by_id})
    return out


def gate_suppressions(st, items):
    """Suppressed lines for what the gate itself hides: switch files, pauses, filters and guard exceptions."""
    g = guard()
    armed = os.path.exists(g.path("ENFORCE-ON"))
    if "armed" in st and st["armed"] != armed:
        suppress("ENFORCE-ON %s since the last pass" % ("created" if armed else "removed"), "*")
    st["armed"] = armed
    if not armed:
        suppress("ENFORCE-ON absent: the gate only logs what it would refuse", "*")
    if os.path.exists(g.path("HOLD")):
        suppress("HOLD present: the gate refuses nothing", "*")
    for i in items:
        if not g._owed_item(i):
            suppress(g._wave_exempt(i.get("branch")) or "branch or leftover younger than branch_min_age_min", i["id"])
        elif not g.owner_session(i):
            suppress("no owner session registered", i["id"])
    try:
        with open(g.path("guard-errors.log")) as f:
            rows = [json.loads(r) for r in f.read().splitlines()[-200:] if r.strip()]
    except (OSError, ValueError):
        rows = []
    since = st.get("guard_errors_at", 0)
    for r in rows:
        if r.get("at", 0) > since:
            suppress("guard exception in %s (that stop was not checked)" % r.get("where"), r.get("error"))
    st["guard_errors_at"] = max([since] + [r.get("at", 0) for r in rows])


def run(now, source, forget=True):
    """One pass: collect, own, stamp, write the report, wake the owners; returns the report document."""
    g = guard()
    _SUP.clear()
    got = source.collect(now)
    for rule, item in got.get("suppressed") or []:
        suppress(rule, item)
    failed = got.get("failed") or []
    raw = list(got.get("items") or [])
    down = {f.split(":")[0] for f in failed}
    have = {i["id"] for i in raw}
    for i in (g._load(g.cfg()["report"], {}) or {}).get("items") or []:
        if i.get("collector") in down and i["id"] not in have:
            raw.append(dict(i, unverified=True))  # a failed read never drops an overdue item: keep it, marked unknown
            suppress("collector failed (%s): item carried unverified from the previous pass" % i["collector"], i["id"])
    st = g._load(g.path("watch-state.json"), {}) or {}
    items = build_items(raw)
    gate_suppressions(st, items)
    stamp_seen(st, items, now, healthy=not failed, forget=forget)
    doc = {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "items": items, "escalations": escalations(st, items, healthy=not failed),
           "suppressed": list(_SUP) + [{"rule": "collector failed: its items are missing this pass", "item": f} for f in failed]}
    doc["notices"] = [n for n in got.get("notices") or [] if isinstance(n, dict)]
    g._save(g.cfg()["report"], doc)
    if forget:
        g._save(g.path("watch-state.json"), st)
        try:
            doc["woke"] = g.wake(now.timestamp())
        except Exception as e:  # noqa: BLE001 - a failed wake never loses the written report
            g.record_error("wake", e)
    return doc


def main():
    g = guard()
    doc = run(dt.datetime.now(dt.timezone.utc), g.source(), forget="--report" not in sys.argv)
    for i in doc["items"]:
        print("%s owner=%s age=%s min: %s" % (i["id"], i["owner"], i["age_min"], i.get("next", "")))
    for line in doc.get("woke") or []:
        print(line)
    for e in doc["escalations"]:
        line = "%s owner=%s refusals=%d first_seen=%s" % (e["id"], e["owner"], e["refusals"], e["first_seen"])
        print("ESCALATED " + line)
        p = g.item_state_path(e["id"])
        gate = g._load(p, {}) or {}
        if gate.get("announced_at") != gate.get("escalated_at"):  # one monitor event per escalation
            print("ESCALATED-NEW " + line)
            if "--report" not in sys.argv:
                g._save(p, dict(gate, announced_at=gate.get("escalated_at")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
