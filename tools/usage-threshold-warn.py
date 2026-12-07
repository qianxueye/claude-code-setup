#!/usr/bin/env python3
"""Example trigger: exit 3 and print a warning when rate_limits.seven_day.used_percentage in a rate-limits JSON reaches a threshold.

Run it from a timer or a status hook, then start tools/lane-wind-down.py on exit 3.
"""
import json
import math
import os
import sys


def main(argv):
    path = os.path.expanduser(argv[1] if len(argv) > 1 else "~/.claude/rate-limits.json")
    warn_at = float(argv[2] if len(argv) > 2 else os.environ.get("LANE_WARN_AT", "85"))
    pct = None
    try:
        with open(path) as f:
            doc = json.load(f)
        for holder in (doc.get("rate_limits"), doc):
            week = holder.get("seven_day") if isinstance(holder, dict) else None
            try:
                v = float(week["used_percentage"]) if isinstance(week, dict) and "used_percentage" in week else None
            except (ValueError, TypeError):
                v = None
            if v is not None and math.isfinite(v):
                pct = v
                break
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if pct is None:
        print("usage unknown: no numeric rate_limits.seven_day.used_percentage in %s" % path)
        return 2
    if pct >= warn_at:
        print("weekly usage %.1f%% >= %.1f%%: start the lane wind-down (tools/lane-wind-down.py)" % (pct, warn_at))
        return 3
    print("weekly usage %.1f%% below %.1f%%" % (pct, warn_at))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
