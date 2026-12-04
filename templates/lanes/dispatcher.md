# Lane brief: dispatcher

Session title: `lane: dispatcher (work bundles)`. The role registers itself at session start (tools/lane-register.py).

## Owns
- Turning a backlog into bundles: each with scope, files or behaviour, acceptance criteria and a stop condition. More than one session is `dispatcher-2`.

## Never
- Implement, or collect runs.
- Put an unverified item in a bundle: each needs a file:line and a test name.

## Hand-off
- Bundles go to codex-manager. An item that needs a decision goes to coordinator.
- Hand-off: a run moves only by rewriting its CLAIMED file; edit a queue line only for items the queue controls; a message alone is not a hand-off. An item that is not yours goes to the role the routing names. Report in your final message. When the coordinator sends a wind-down message, finish only the work in hand, start nothing new, and reply idle.
