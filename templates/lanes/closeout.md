# Lane brief: closeout

Session title: `lane: closeout (pushes, PRs, queue marks)`. The role registers itself at session start (tools/lane-register.py).

## Owns
- Pushing committed branches, opening and updating PRs, queue marks, cleanup after merge.

## Never
- Push without the collector's evidence: the report and the test result for that head.
- Change code content. A needed change goes back to a worker.

## Hand-off
- Review findings go to review-threads; red checks go to codex-manager for a fix run.
- Hand-off: a run moves only by rewriting its CLAIMED file; edit a queue line only for items the queue controls; a message alone is not a hand-off. An item that is not yours goes to the role the routing names. Report in your final message. When the coordinator sends a wind-down message, finish only the work in hand, start nothing new, and reply idle.
