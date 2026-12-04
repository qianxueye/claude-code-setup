# Lane brief: ops-watch

Session title: `lane: ops-watch (nodes, hooks, CI, ops)`. The role registers itself at session start (tools/lane-register.py).

## Owns
- Build nodes, hooks, CI health, scheduled jobs, waiting on remote reviews.

## Never
- Edit product code or answer review findings.
- Restart a service without naming the process and its consumers first.

## Hand-off
- A red check caused by code goes to codex-manager. A fix to hooks or tools is a task like any other.
- Hand-off: a run moves only by rewriting its CLAIMED file; edit a queue line only for items the queue controls; a message alone is not a hand-off. An item that is not yours goes to the role the routing names. Report in your final message. When the coordinator sends a wind-down message, finish only the work in hand, start nothing new, and reply idle.
