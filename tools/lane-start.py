#!/usr/bin/python3
"""Print the standard start brief, model and effort for one lane role from lanes.json (LANES_JSON, default ~/.claude/tools/lanes.json)."""
import json
import os
import re
import sys

LANES = os.path.expanduser(os.environ.get("LANES_JSON") or "~/.claude/tools/lanes.json")


PKG = "pkg-"


def brief(role, doc, name=None):
    r = doc["roles"][role]
    marker_role = PKG + name if name else role
    common = doc.get("common") or {}
    out = ["%s: %s" % (doc.get("marker", "lane-role"), marker_role), "model: %s  effort: %s" % (r["model"], r["effort"]),
           "rulings: " + ", ".join(doc.get("rulings", []) + r.get("rulings", []))]
    out = [x for x in out if x != "rulings: "]
    for title, items in (("Duties", r.get("duties")), ("Woken only for (one message carrying a record id)", r.get("woken_for")),
                         ("Escalate to the coordinator", r.get("escalates")),
                         ("At start", common.get("start")), ("Tools", common.get("tools")),
                         ("After a Claude account switch", common.get("after_account_switch"))):
        if items:
            out += [title + ":"] + ["- " + x for x in items]
    mons = r.get("monitors") or []
    out.append("Monitors: " + ("none" + (" (%s)" % r["note"] if r.get("note") else "") if not mons else ""))
    out += ["- %s (Monitor, %d min, re-arm %s): %s" % (m["name"], m["timeout_min"], m["rearm"], m["command"]) for m in mons]
    if r.get("crons"):
        out += ["Crons:"] + ["- %s (recurring, every %d min): %s" % (c["name"], c["every_min"], c["prompt"]) for c in r["crons"]]
    return "\n".join(out)


def main(argv):
    doc = json.load(open(LANES))
    args = argv[1:]
    name = None
    if args and args[0].startswith(PKG) and len(args[0]) > len(PKG):
        args = ["package", args[0][len(PKG):]]
    if len(args) == 2 and args[0] == "package" and re.fullmatch(r"[a-z0-9][a-z0-9-]*", args[1]):
        name = args[1]
    elif args != ["package", "--registered"] and not (len(args) == 1 and args[0] in doc["roles"] and args[0] != "package"):
        print("usage: lane-start.py <role> | package <name>; roles: " + ", ".join(doc["roles"]), file=sys.stderr)
        return 2
    ref = doc["roles"][args[0]].get("refuse")
    if ref:
        print("lane-start.py %s refused (%s): the role is switched off in lanes.json." % (args[0], ref), file=sys.stderr)
        return 1
    print(brief(args[0], doc, name))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
