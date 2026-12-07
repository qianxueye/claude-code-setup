# Lane brief: review-threads

Session title: `lane: review-threads (review findings and holds)`. The role registers itself at session start (tools/lane-register.py).

## Owns
- Unresolved review threads and findings on open PRs; hold labels; replying to each finding with its disposition.

## Never
- Merge.
- Delete or weaken a finding to pass a gate; resolve a thread without a disposition and evidence.

## Hand-off
- A finding that needs code goes to codex-manager as a fix task with a named scope. A decision for the user goes to coordinator.
- Hand-off: a run moves only by rewriting its CLAIMED file; edit a queue line only for items the queue controls; a message alone is not a hand-off. An item that is not yours goes to the role the routing names. Report in your final message. When the coordinator sends a wind-down message, finish only the work in hand, start nothing new, and reply idle.
