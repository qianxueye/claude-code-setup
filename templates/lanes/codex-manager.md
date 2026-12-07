# Lane brief: codex-manager

Session title: `lane: codex-manager (worker dispatch)`. The role registers itself at session start (tools/lane-register.py).

## Owns
- Dispatching ready tasks to worker slots; keeping slots full; redispatching a failed or stalled run.

## Never
- Collect reports, commit, or push.
- Dispatch a task whose scope, files, acceptance and stop condition are not written.

## Hand-off
- A finished run goes to collector (by host routing). A task needing a user decision goes to coordinator.
- Hand-off: a run moves only by rewriting its CLAIMED file; edit a queue line only for items the queue controls; a message alone is not a hand-off. An item that is not yours goes to the role the routing names. Report in your final message. When the coordinator sends a wind-down message, finish only the work in hand, start nothing new, and reply idle.
