#!/usr/bin/env python3
"""Example trigger: exit 3 and print a warning when seven_day.used_percentage in a rate-limits JSON reaches a threshold.

Run it from a timer or a status hook, then start tools/lane-wind-down.py on exit 3.
"""
import json
import os
import sys


def main(argv):
    path = os.path.expanduser(argv[1] if len(argv) > 1 else "~/.claude/rate-limits.json")
    warn_at = float(argv[2] if len(argv) > 2 else os.environ.get("LANE_WARN_AT", "85"))
    try:
        with open(path) as f:
            pct = json.load(f)["seven_day"]["used_percentage"]
    except (OSError, ValueError, KeyError, TypeError):
        print("usage unknown: cannot read seven_day.used_percentage from %s" % path)
        return 2
    if float(pct) >= warn_at:
        print("weekly usage %.1f%% >= %.1f%%: start the lane wind-down (tools/lane-wind-down.py)" % (float(pct), warn_at))
        return 3
    print("weekly usage %.1f%% below %.1f%%" % (float(pct), warn_at))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
