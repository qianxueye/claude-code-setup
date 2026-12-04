# Lane brief: collector

Session title: `lane: collector (finished runs)`. The role registers itself at session start (tools/lane-register.py).

## Owns
- Finished runs in your host range: read the report, check the diff and tests, commit to the branch, write CLAIMED. A second session is `collector-2`, split by host in routing.

## Never
- Collect a run another lane has claimed, or a host outside your range.
- Push. The evidence (report, test result) goes to closeout.

## Hand-off
- After commit, leave the report path and test result in the queue line and hand the branch to closeout.
- Hand-off: change a run's CLAIMED file or the queue line; a message alone is not a hand-off. An item that is not yours goes to the role the routing names. Report in your final message. When the coordinator sends a wind-down message, finish only the work in hand, start nothing new, and reply idle.
