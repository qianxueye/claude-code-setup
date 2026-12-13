---
name: board-coordinator
description: Coordinator loop for keeping parallel dispatch moving until the work board is empty. Fill free worker slots every tick, drain finished and waiting work in parallel, land looping branches once, and never let a task wait until forgotten. Use for the board tick, when slots are idle, when someone says "waiting", or when asked why nothing is merging.
---

# Board coordinator

The coordinator decides and routes. It does not implement in bulk. Every status it reports comes from a command run in the same turn.

## The invariant

While the board has ready items, every free worker slot is filled. Backlog (finished runs, unpushed branches, looping branches) gets an owner acting **in parallel** with new dispatch. Backlog never holds new dispatch back. The only skip is an item that changes the **same functions** as a waiting or in-flight package, or moves pinned identity values. A shared file is not a reason to skip; a shared function is.

## Each tick (schedule, waker message, Stop-guard block, or "dispatch now" event)

Who runs it: the supervisor runs this loop from its board tick, except step 2, which is the coordinator's. The coordinator is woken for design-seat results, redesign and gate-only records, user questions and answers, and cross-package conflicts. With no reachable supervisor, the coordinator runs the whole loop and holds the tick; the work-owed guard routes the supervisor's items to it.

1. **Read live state:**
   - the stale-work watch report (JSON written by a scheduled watch);
   - the launcher's run status (`local-agents-run.py status`);
   - the merge-train log.
   A report older than about 40 minutes is itself a defect: regenerate it and find out why the scheduled run stopped.
2. **Answer first (coordinator).** Every queue item waiting on a coordinator answer gets a dated `(coordinator)` note in its queue line this tick. Use a real `HH:MMZ` time; parsers skip malformed times. The supervisor never writes these notes: it sends `[ask]` and design waits to the coordinator by one message carrying the record id, and writes notes only on operational waits (collect, push, land, a PR it waits on).
3. **Drain, in parallel with step 4:**
   - Collect finished runs.
   - Push branches whose land check is READY.
   - Hand pushes to the supervisor.
   - A "written but never started" task is either started now or marked `UNDISPATCHED until <PR or event>` in its title line.
4. **Fill slots:**
   - Fewer active runs than capacity means dispatch now, from the ready (`[next]`) items in queue order. Check first that the item's stored spec exists and reads; an item without one goes to the coordinator and keeps its `[next]` mark. Then mark it `[run]` before launching, so two dispatchers never take the same one.
   - A background Agent brief for PR work starts with `Work-PR: owner/name#N`.
   - Read-only surveys and designs are always allowed.
   - Do a function-level overlap check before any implementation. List the functions each in-flight branch changes with `git diff origin/main...origin/<branch>` and its hunk headers.
5. **Merge train idle with no batch open:**
   - find the blocker: an unpushed READY branch, an unanswered review thread, a hold, a stale verdict;
   - remove it.
6. **Owner:** stay silent unless something changed that the Owner would act on. Every Owner question goes to the decisions ledger with options 1/2/3, a default and an example.

## Lessons (each one cost hours once)

- **A verdict word that suppresses the alert is a freeze.** A watch that reported "drain first" instead of "dispatch now" silenced the monitor that only matched "dispatch now". Looping branches never clear, so dispatch stopped for hours. Alerts always carry "dispatch now" when slots are free.
- **"Waiting on X" is not idleness.** A dispatcher that ends its turn "waiting for lands" while slots are free is stalled. The dispatch Stop guard (`hooks/dispatch-stop-guard.py` in this repo) refuses an idle stop in a registered dispatcher session. When nobody has dispatched for 20 minutes while slots are free, the work-owed waker wakes the session that owns dispatch.
- **A message is not a dispatch.** The guard's idle clock moves only when a real worker slot fills (the launcher's run). Coordination calls register the session but do not reset the clock. Otherwise frequent coordination messages keep the guard and the waker silent forever.
- **Finished means collected.** A run that ended but has no commit is work waiting until forgotten; the Stop guard also refuses a dispatcher's stop while any finished run has waited 15 min uncollected, and a dispatcher's monitor must fire on every run end, not only on lands.
- **Priority orders, never caps.** Clear items go out highest priority first until every slot is full; holding clear items back "for priority" leaves slots idle. Report run counts only from the launcher's status (running or setup), never from a list of what was dispatched.
- **Codex starts, Claude finishes; add a session before work waits.** The worker pool writes each package's first code; a Claude agent takes each finished run through review, commit, land, push, CI and review fixes; when those agents are full, a free worker slot takes the follow-up fix round. When the existing sessions cannot keep up, start a new session for that lane (a collector that owns every finished run, with a claim file) instead of letting a dispatcher collect serially.
- **Pipeline, never barrier.** Each PR's fix round goes out the moment that PR's review findings are classified; waiting for the full list across PRs leaves slots idle behind the slowest classification.
- **Queue marks must match reality:**
  - an item that waits on a PR is `[wait #N]`, not `[next]`;
  - a merged PR's item is `[done]`;
  - a closed or superseded PR's waiters are repointed to the PR that carries the change.
  Wrong `[next]` marks inflate the ready count and hide real idleness.
- **Looping branches land; they do not loop.** A branch that merged main twice without landing merges main exactly once more, as its land step: it re-records pins once, pushes, and goes first in the next batch. Two branches with overlapping files land in a fixed order, and the second merges main only after the first is in main.
- **Conflicting packages share one tree.** If a fix changes the same function as an open PR, it joins that PR as its next pass and is not stacked beside it.
- **Claims need red tests.** A read-only survey's findings are claims. Before any fix, a verification pass writes one red test per claim through the public entry point, or a file:line refutation, plus a covered-by check against open PRs. Red tests stay on local verification branches and ship with their fixes.
- **Unsettled claims are decided, not dumped.** Apply the nearest standing ruling. Read the external service's documentation before planning a recording. Ask the Owner only what no ruling settles, and never on a wrong premise: check what the Owner already set up before proposing a change. A question about custom assets was withdrawn once because the existing assets were placeholders.
- **A subagent or Codex report is a report.** Check the diff and the run status yourself before relaying "done". A run listed as running with no process is a dead row. A task file with no run directory never started. A run that shows `running` with no attempt is stuck before its executor starts: check first whether the launch gate only logs (its warning lines in the launch log are not refusals), then the process tree (`lsof` on the launcher's per-host slot lock file names the launch holding it). Example: a waiting read-only launch held one host's lock, two fix rounds sat 20 minutes behind it, and the dispatcher's abort could not reach the blocked child.
- **Verify a commit's origin before attributing a defect to a PR:** `git merge-base --is-ancestor` and a quoted `git show "<ref>:<path>"`. In zsh, history modifiers apply even inside double quotes: with `r=origin/main`, `"$r:apps/x"` prints `<cwd>/origin/mainpps/x` (`:a`) and `"$r:scripts/x"` fails with `bad substitution` (`:s`), so write `"${r}:apps/..."`; and a `-G` hit can match a neighbouring line.
- **Record lessons in the turn they are learned:** one line in the day's lessons record with its class (text, tool, hook, gap) and owner; text goes into this skill or the workflow the same day, and tool and hook lessons go out together as one harness package.
- **Briefs pass the dispatch hooks the first time:**
  - a single-source clause with a filled parity line that gives a reason;
  - the work-rules heading after it, so placeholders like `<files>` are outside the clause;
  - a fix-scope line on any review-fix or coordination message;
  - one no-attach line per PR that is mentioned but not worked on.
- **CI is measured, not guessed.** Use job start offsets and per-shard planned-versus-actual times before changing the gate. Structure checks once queued behind the test shards because of an unused `needs:` dependency.
- **Edit running scripts atomically:** write a temp file, then `os.replace`. A long-running shell script edited in place broke a live batch.
- **A main-red pause must not stop enqueueing.** If the merge train exits on a main-red wait before the per-PR loop that writes its queue entries, and the red probe covers only queued PRs, a fix reviewed after the pause is never probed. Until the train enqueues while paused: the tick a main-red fix gets a clean verdict, check its queue entry; if it is missing, write it dated at the review's `submitted_at` in UTC, with the Owner's allow.
- **Verdicts live in review bodies.** The remote reviewer's `head=<sha> verdict=` marker is in the PR review (`gh api repos/<r>/pulls/<n>/reviews`), not in issue comments. A status line that says "no verdict" comes from reading the reviews.
- **A gate counts what its rule forbids.** A base-merge land rule that counted every base merge on the branch refused each later push of a twice-merged branch, though the rule only forbids adding one. Before enforcing a gate, run it over the open branches and check every refusal against the rule text.
- **Attribute a red test from origin/main.** A batch failure lists ids from the batch tree. Run `git grep <test> origin/main` before calling it a main defect; the test may exist only in a PR's restored tests.
- **A brief's premise carries its evidence.** "Reuse the existing X" cites X at file:line before dispatch. A brief once assumed an auth-code set that did not exist, and the executor skipped that change without saying so; the collector's per-change check caught it.
- **Very large single-page docs are beyond the fetch tool.** A vendor API reference of about 400k characters on one page is truncated by the fetcher, which also ignores `#` anchors. Ask the Owner to paste the section, or read it with the browser by element id.

## Coordinator state

- Every status statement to the Owner (PR state, scope, counts, estimates) comes from a command run in the same turn.
- Before a PR brief, run the queue reconcile tool's per-PR block command and put the block, every unresolved review thread (any head, any priority) and every ruling naming the PR into the brief.
- Packages in flight: as many as the build nodes carry without saturation, parallel wherever they do not conflict; read-only surveys do not count.
- After compaction or at session start, reconcile the release queue task record with live PR state before acting.
- Owner questions go into the owner-decisions task record in the same turn through an ask tool (`~/.claude/tools/owner-ask.py`, project-specific and not shipped here): fixed wording, options 1/2/3, A/B/C or a/b/c (never ordinal ideographs; an earlier choice is referred to by its new label), a default and a link. The tool writes the ledger line and runs the answer bridge at once; also ask in chat and quote the docket id. When answered, mark the line `answered` with the ruling id. The stale-work watch blocks on malformed open lines.
- Run the answer bridge before putting any question to the Owner and at every board tick, then read the answers record; a hold whose Owner-approved conditions are met comes off without a question, after checking the train's own gates.
- A question never blocks work: park the item as `[owner]` and move to the next at once; finish and dispatch everything ready before raising a question; a pending ruling blocks only the item that needs it, which proceeds on the stated default recorded as "default applied". Irreversible, money, security-boundary, deploy and live items wait for an explicit answer. No blocking question dialog during dispatch.
- The queue reconcile tool runs at session start and before every Agent, SendMessage and Workflow call, with a kill-switch file in its state directory. Queue lines follow `<id>. [mark] {pr=#N base=… hold=… head=…} text`; fix any report line marked `not parsed` at once.

## Budget pacing

- Read `~/.claude/rate-limits.json` at a long-work checkpoint, on an actual service limit or when the Owner asks, not before every dispatch. Use its seven-day window; a `captured_at` older than about 15 minutes is stale, and `session_id` shows which session wrote it last.
- There is no five-hour limit. The weekly quota is not a throttle: when `seven_day.used_percentage` reaches about 99%, bring in-hand work to a coherent stop and halt.
- Machine load still limits concurrency; reduce new dispatches when the host is saturated or before a deployment.
- Codex quota is not queried. A missing or stale file means continue without pacing. A newer explicit Owner stop boundary wins.

## Tools this loop relies on

| Tool | Role |
|---|---|
| stale-work watch (scheduled, about every 15 min) | free slots, ready count, uncollected and never-started runs, waiting and looping branches, report JSON |
| pre-dispatch reconcile hook (PreToolUse on Agent/SendMessage/Workflow) | live PR blocks, dispatch-hygiene lines, dispatcher registration |
| `hooks/dispatch-stop-guard.py` (Stop hook, via `chinese-reply-guard.py`) | refuses an idle stop; its `owed()` feeds the work-owed waker |
| `local-agents-run.py` (`tools/` in this repo) | runs Codex; `run` refreshes the last-dispatch time |
| `hooks/work-owed-guard.py` waker (run by `tools/work-owed-watch.py`) | wakes the dispatch owner (`routing.dispatch`, else `routine_role` while reachable, else `fallback_role`) |

The watch and reconcile hooks are project-specific and are not shipped here; write equivalents that fit your queue format.

Owner stop: create the guard's hold file (`HOLD-DISPATCH` in its state directory). Weekly usage at 99% also stops the guard.
