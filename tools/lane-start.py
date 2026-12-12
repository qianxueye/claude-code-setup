#!/usr/bin/python3
"""Print the standard start brief, model and effort for one lane role from lanes.json (LANES_JSON, default ~/.claude/tools/lanes.json)."""
import json
import os
import sys

LANES = os.path.expanduser(os.environ.get("LANES_JSON") or "~/.claude/tools/lanes.json")


def brief(role, doc):
    r = doc["roles"][role]
    common = doc.get("common") or {}
    out = ["%s: %s" % (doc.get("marker", "lane-role"), role), "model: %s  effort: %s" % (r["model"], r["effort"]),
           "rulings: " + ", ".join(doc.get("rulings", []) + r.get("rulings", []))]
    out = [x for x in out if x != "rulings: "]
    for title, items in (("Duties", r.get("duties")), ("Escalate to the coordinator", r.get("escalates")),
                         ("At start", common.get("start")), ("Tools", common.get("tools")),
                         ("After a Claude account switch", common.get("after_account_switch"))):
        if items:
            out += [title + ":"] + ["- " + x for x in items]
    mons = r.get("monitors") or []
    out.append("Monitors: " + ("none" + (" (%s)" % r["note"] if r.get("note") else "") if not mons else ""))
    out += ["- %s (Monitor, %d min, re-arm %s): %s" % (m["name"], m["timeout_min"], m["rearm"], m["command"]) for m in mons]
    crons = r.get("crons") or []
    out.append("Crons:" + (" none" if not crons else ""))
    out += ["- %s (every %d min): %s" % (c["name"], c["every_min"], c["prompt"]) for c in crons]
    return "\n".join(out)


def main(argv):
    doc = json.load(open(LANES))
    if len(argv) != 2 or argv[1] not in doc["roles"]:
        print("usage: lane-start.py <role>; roles: " + ", ".join(doc["roles"]), file=sys.stderr)
        return 2
    print(brief(argv[1], doc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
