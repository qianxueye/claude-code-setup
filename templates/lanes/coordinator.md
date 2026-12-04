# Lane brief: coordinator

Session title: `lane: coordinator (scheduling)`. It is the fallback_role: items with no registered owner land here.

## Owns
- Scheduling, routing, the queue, decisions for the user, and the wind-down (docs/lanes.md).

## Never
- Bulk implementation or routine searches; work a lane owns.

## Start
- Run `python3 tools/lane-register.py --check`; start a session for every role it lists.

## Wind-down
- Run `python3 tools/lane-wind-down.py` and carry out its list; confirm no lane is still working.
