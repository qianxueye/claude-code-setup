# Development and commit workflow

The standard path of a change from dispatch to cleanup, for every project that uses this harness.
Each rule ends with its enforcer: `[name]` is a hook or tool that refuses or performs the step, `[name: report]` only reports, `[manual]` means nothing enforces it yet.
Precedence: an explicit Owner instruction, then the project overlay, then this file. Owner holds, stop instructions and required gates always win.
Tools live in `~/.claude/tools`, hooks in `~/.claude/hooks`.

Terms
- Package: one self-contained, revertible change with one owner; it becomes one PR or folds into an open one.
- Run: one executor session (a Codex run or a Claude subagent) working on a package.
- Land step: the last step of a branch: its single base merge, the pin re-record, the final targeted tests, the push.
- Merge queue: the batching tool that merges ready PRs after a batch gate.
- Lane: a session that owns one stage (dispatch, collection, review threads, close-out).
- Wave: the packages of one triage, started from one recorded base commit, integrated and verified together, published as one PR and merged as one batch.

## 1. Dispatch

- Verify live issue, PR and branch state before writing a brief; stop if the item is already delivered. [manual]
- Look for a branch or worktree already carrying the item (`git branch --list`, `git worktree list`, open PRs); it folds into that PR, never a new run. [manual]
- Open a wave with one triage: `wave.py open` takes the named items (`--item`, `--pr`) and the opening lane's own ready items (`--lane`, the lane named in an item's newest note), records the base commit, the members that already have a PR and the close deadline; each new run joins with `local-agents-run.py run --wave <id>` and starts at that base. A wave takes packages of one type, so its PR holds one type. [wave.py, local-agents-run.py]
- Before a parallel wave, run `conflict-matrix.py --repo <clone> --open-prs --local-ahead --fetch`, generated files excluded. [conflict-matrix.py: report]
- Packages with a real conflict (overlapping hunks or a shared migration chain) share one worktree and one PR; overlap without a conflict runs in parallel. [conflict-matrix.py: report]
- Work that depends on an unmerged PR stacks on that PR's pushed head instead of waiting; the stacked PR names its base, merge order and acceptance. [manual]
- Fill every free executor slot from ready board items on each tick, unasked; skip only items that change the same functions as in-flight work. [dispatch-stop-guard]
- Waiting or looping work gets an owner in parallel; it never holds back new dispatch. [stale-work-watch.py: report]
- A dispatching session arms a recurring board tick at its start (default every 20 min, plain configuration) and runs until the board is empty. [manual]
- Session split at the start of a body of work: one coordinator that dispatches and reports only; one lane per stage with a steady stream (collection, review threads, close-out); one lane per independent area with its own run stream (for example a refactor, a documentation sweep, a wave). The default is 1 + 3 + the number of areas, with a soft cap of 8 sessions (plain configuration). [manual; lane-register.py --check lists unregistered roles]
- A new session opens only for a new independent area, a lane within 10% of context exhaustion (plain configuration), or work the Owner asks to run separately. Free executor slots add runs and subagents, never sessions. [manual]
- A backed-up lane collects through its own typed subagents, with no fixed cap: machine load limits how many a lane opens at once. Open them when 2 or more finished runs have waited on the lane for more than 10 minutes (plain configuration), for independent read-only checks (copy review, diff against the Fix scope), and for investigations whose result the lane needs in the same turn. The lane stays the owner: subagents report to it, and it commits, publishes and retires. A subagent never writes a worktree another writer holds, publishes, or retires. [manual]
- Supervisor lane: one Sonnet session at medium effort, marked `<marker>: supervisor`, owns the merge-queue and stale-work-watch monitors; collects, retires and routes ended runs; triages a batch gate failure (names the culprit with evidence, marks it draft, lifts the pause); routes free slots; and writes the verdict marker for a head whose only findings are P2/P3 with 0 unresolved threads. It escalates to the coordinator redesign and gate-only records, Owner questions, design choices, cross-lane conflicts, holds and drop markers. While it is registered, monitor and ended-run wakes route to it; held PRs the coordinator owns stay with the coordinator. [routing.json, role-autoregister]
- Session effort follows the complexity of a lane's work, never its area: the strong model at high for the coordinator and for lanes that design or redesign trading, money or protection mechanisms; the strong model at medium for collection, landing, review-thread, refactor and specified-harness lanes; Sonnet at medium for the supervisor and documentation lanes; xhigh or max only for a single bounded design seat the coordinator names. The coordinator re-sets a lane's effort when its work changes class. [manual]
- Standard lane start-up: one plain-configuration file (`lanes.json`) defines per role the model and effort, duties and escalations, the exact monitors to arm and re-arm, the start-up hooks and tools, and its rulings; `lane-start.py <role>` prints the standard brief, the coordinator starts or replaces a lane only from it, and the role marker injects that role's checklist at registration. [lane-start.py, role-autoregister]
- PRs are split by type of change (for example test slimming, refactor, defect fix, feature, documentation; the overlay may name its own list): group small items of one type and one area (default 3 to 5, plain configuration) into one run and one PR; items of different types never share a PR. [manual]
- Route by complexity, never by the area a task touches: mechanical work (a verified tool or an explicit edit list) to the cheap tier, specified work with explicit steps to the standard tier, work the executor must design or judge (ambiguous requirements, cross-module invariants, concurrency) to the strong tier. The overlay names agents and models. [manual]
- A coding run on a build node may go through `rdispatch.py run` with a spec on stdin (goal, allowed_write_paths, verify_cmd, base, branch): it checks the write-path whitelist, the diff cap and the verify command itself, repairs, moves across nodes and models, and returns a short receipt. Wave members keep `local-agents-run.py run --wave`. [rdispatch.py, remote-dispatch-guard]
- Executor choice: a dispatch sets the rdispatch difficulty with a one-sentence reason and leaves `provider` unset, so the configured level ladder picks the model. A provider pin at or below `provider_reason_max_level` needs a reason specific to that task; a design record names no executor; rdispatch never raises a run's level by review round. [rdispatch.py: refuses such a pin without `provider_reason`]
- Codex launch facts: launch `local-agents-run.py` with `LANG=en_US.UTF-8` (unset, `initdb` fails with "invalid locale"); a run directory made by hand blocks the launch ("already holds a run"), so let local-agents-run create run directories. [manual]
- A measurement probe (cache, latency, cost) builds its request through the product's own request builder (schema projection, framing, instruction placement), so the API never refuses it before the model runs and its result applies to the real route; state every deviation from the route in the report. [manual]
- The advisor follows its default consultation timing (the tool's own guidance) until the Owner arranges otherwise. [manual]
- Every Agent, SendMessage and Workflow call carries the dispatch-hygiene block (waiting and looping branches, these rules). [pre-dispatch hook]
- A brief that starts a lane session carries a `<marker>: <role>` line so the stop guard and the waker route to that session. [role-autoregister]
- Briefs go inline in the dispatch call or into a task record, never into a file. [block-record-files]

Every brief states:
- the exact clone or worktree path (never a sibling's), the base ref, and the live state to re-verify first;
- a `Fix scope:` line per defect, the files it may change, and the files it must not change;
- checks: the existing test ids or files the change touches, never whole directories; no new test unless the Owner approved it;
- commit rules (below), and whether this dispatch publishes; no background waits, so an executor that would wait on CI reports back;
- never `stray-procs.sh --kill`; run `stray-procs.sh <own worktree>` before reporting;
- an acceptance step or verify command names only tools and commands verified to exist on the default branch, with file:line or the CLI subcommand; a step no command can perform is not demanded;
- infrastructure behaviour a finding or design needs (transport, TLS, proxy, retries, parsing, scheduling): the existing dependency, the stdlib or a mature maintained library to use, or the one-line reason for writing it by hand. [manual]
- output: changed files with file:line, exact commands and counts, how the defect was reproduced, pins to re-record, what was not done.
[local-agents-run.py templates and the Codex AGENTS.md for Codex; manual for subagent briefs]

## 2. Work

- One writer per clone or worktree; a parallel verifier gets its own `git worktree add`. Check that no live agent owns a worktree before dispatching into it. [manual]
- Branch fresh from the current default branch; never reuse a merged branch. [block-git-stash: report (logs new branches)]
- Never `git stash`; never move work between trees by copying files or patches (`cherry-pick`, `am`, `apply`); merge the branch instead. [block-git-stash]
- Commit each coherent step; a rollback is one revert commit. How the defect was reproduced goes in the report and the PR body. [manual]
- Commit early (about 40 tool calls to the first commit is a sizing signal). An executor at its turn limit is still alive: never take over its worktree. [manual]
- No base merge during the work; the single base merge belongs to the land step. [manual; main-merge-guard refuses a second one]
- A wave member works unpushed: targeted existing tests on a build node, no PR and no base merge until the wave closes. [wave.py]
- Never compute or edit hash pins (fingerprints, prompt hashes, identity pins, generated manifests) during the work; list them as `pins to re-record`. [local-agents-run.py fix template]
- Add no test by default: what real work can verify is let through, and existing tests stay the gate. A change that needs a new test asks the Owner first, with the reason. [manual]
- Run only the existing tests of changed files and of files that import changed code, on a build node. [node-check.py]
- Never run whole directories or the full suite before the merge queue; the batch gate runs the full suite. [manual]
- Each kind of verification runs once per final head; reuse a pass for unchanged behaviour. [manual]
- Run tests in the foreground with a timeout; no background jobs, no wait loops. [manual]
- Every retry is bounded: a fixed count, short waits then long waits, then a named end state. [manual]
- Change only what each defect needs, delete code a fix replaces; a PR under review takes no new scope. [manual]
- Where a choice may have several options in future (provider, runner, model, count, path), read a variable or configuration instead of writing a literal. [manual]

## 3. Collect

- Collect each ended run in the turn it ends (read the report, compare the diff with the brief's Fix scope, commit), then refill the slot. [stale-work-watch.py: report]
- An accepted rdispatch patch is already applied to the branch's local worktree: review and commit it like a collected run. A handback (exit 3) belongs to the dispatching session: take it over, then `rdispatch.py ack <id>`; `rdispatch.py reap` closes a dispatch whose dispatcher process is gone. [remote-dispatch-guard: Stop]
- Every open line of work has a wake (a run's completion notice, a Monitor, the board tick); give a line with no wake one before the turn ends. [manual]
- An executor's claim counts only with commands and result counts; verify the diff and the reproduction yourself. [manual]
- Tracking counts Claude subagent and session work as well as Codex runs, matched by branch ancestry and patch-id against pushed PR heads and the default branch. [stale-work-watch.py, local-agents-run.py auto-collect]
- Retire a run as soon as its work is in a pushed PR, so the board never shows it as waiting. [collect-to-pr.py --retire, local-agents-run.py auto-collect]

## 4. Publish

- Outside a wave, a local commit goes into a PR in the same turn: folded into its open PR or the area's bundle PR, or opened as a new PR (a draft when unfinished). [collect-to-pr.py]
- An unpushed committed branch is owed by its owner after 15 min (default, plain configuration) and refuses that session's stop. A wave member is owed only from its wave's close (or close deadline) plus a grace period (default 4 h, plain configuration); unreadable wave state falls back to the 15-minute rule. [dispatch-stop-guard, stale-work-watch.py: report]
- A wave publishes its integration head as one PR when it closes; member branches are never pushed as PRs of their own. `collect-to-pr.py --wave <id> [--spec <json>]` pushes that one PR. The PR gets one review and one fix round. [collect-to-pr.py, wave.py]
- Nothing waits locally for a bundle to fill or for a full preflight; a targeted-test pass on the exact commit is enough to push. [pre-push hook]
- A new PR opens only through `collect-to-pr.py --new`, which decides from open PRs and git ancestry: a branch with no open PR under it opens against the default branch; a branch built on a root PR opens as that PR's single follow-up, or folds into the follow-up it already has; a branch built on a stacked PR folds into it. Any other stack needs an Owner ruling (`--owner-ruling`) and the Owner's signature over it, made with a touch-confirmed SSH key (`--owner-signature`). [collect-to-pr.py, block-gh-body-path]
- Publish with `collect-to-pr.py --repo <key> --branch <b> (--into-pr <n> | --new --title <t> --body-file <f|->) [--draft] [--retire <run>] [--queue <id>]`. [collect-to-pr.py]
  - It refuses a dirty tree, a fold that is not a fast-forward, a branch with nothing beyond the base, and PR text without the configured language.
  - It runs targeted tests unless a pass marker exists for the head, retries network steps with bounded waits, and can be rerun after a failure.
- A PR is one self-contained, working, revertible increment; commit, file or agent counts do not set its boundary. [manual]
- Choose the publish plan with the fewest PRs, review rounds and merge batches that keeps each PR one coherent, revertible increment; one large coherent PR costs less than many small ones. A tool's default never sets the PR count: when a default would open more PRs, change the tool before publishing. [manual]
- A draft whose content is complete and green is marked ready at once, also when stacked; the merge queue takes stacked members with their parent. [manual]
- Unfinished means draft, not `hold`; `hold` is for a safety stop or an Owner hold. [manual]
- A review finding that needs fixing is fixed in the PR under review; a follow-up PR fixes its own findings in place and opens no further PR. Every other finding is recorded as deferred and resolved later in a few batched PRs; PRs open with restraint. [manual]
- PR and issue text follows the owner's language rule; text goes inline or through stdin, never `body=@file`. [block-gh-body-path]
- Never force-push, rewrite published history or bypass a required check without explicit authorization. [manual]

## 5. Review

- Never request or re-trigger a review by comment; the reviewer reviews each head once on its own. [manual]
- A review verdict counts only when its marker names the exact head. [require-remote-review]
- The first review covers the whole diff; later reviews cover only the delta since the last reviewed head (conflict resolutions included, merged base commits excluded). [manual]
- Read both channels, inline threads and the summary comment; one connector's silence clears only that connector. [manual]
- Classify each finding: introduced by or coupled to the PR, fixed in place; independent and pre-existing, tracked separately. P0 and P1 block the merge until answered; P2 and P3 are fixed in place only when they would affect the project's operation (a running service, the gate, deploy or data), otherwise deferred. The overlay may narrow in-place fixes. [merge queue; manual]
- Answer every finding in its own thread (fixed with its commit, own follow-up PR, deferred record, or rejected with a checked reason), then resolve it. [merge queue: skips unresolved threads]
- A finding closes only with file:line at a named commit, plus its covering test where one exists or how real work verified it. [records.py: deferred closure fields]
- Before sending a red-check fix, read the review of the same head and put its findings into that push. [manual]
- Delete review-bot comments that are only quota notices; never delete a finding, a status summary or a human comment. [manual]
- Where a repository has no remote reviewer, the overlay names the local review; the reviewer reads only the diff and reuses the implementer's test evidence. [manual]
- Round cap: a PR reviewed on `max_rounds` (default 3, plain configuration) or more heads since its last redesign gets no further fix round. The lane sends the coordinator a redesign packet: the requirement (issue, rulings and deferred items), all findings clustered by mechanism, the stable part that could merge alone, and the state each mechanism carries with the root of each cluster. The coordinator writes a redesign record; the implementing commit carries `Redesign-Record: <id>`. [round-gate.py pre-push hook]
  - Each record id resets the count once; a reused trailer does not.
  - A push that only merges the default branch passes, and only the branch's own commits are checked: regeneration, re-chains and pins belong inside that merge commit, and a commit after the merge is refused.
  - A precheck or CI failure on a PR past the cap gets a coordinator "gate-only fix" record, not a review round.
  - Rebuilding from the default branch and closing the old PR is a valid redesign; old branches stay as reference until their replacements merge.

## 6. Land

- The land step is the last change on a branch: merge the base once, re-record each hash pin once, run targeted tests on files changed on either side and their importers, push. [main-merge-guard, pre-push hook]
- A branch that merged the base or re-recorded pins twice without landing lands next or folds into the tree it conflicts with; it never merges the base again. [main-merge-guard, stale-work-watch.py: report]
- A branch stacked on a PR that merged through the queue needs no base merge. [manual]
- Prove a hand-resolved conflict keeps both sides (`git show :2:<path>` and `:3:<path>`) and their order, and add importers of hand-resolved files to the land test set. Order: when one side adds a completeness or validity rule for a read (for example unread symbols) and the other side adds a state write from that read, the write runs only after the rule has passed. [manual]
- PRs whose land touches shared counters or generated files (version labels, a version registry, migration numbers, hash manifests, generated indexes) land one at a time in the coordinator's fixed order, so each one's single base merge already contains the previous one; PRs that touch none of them batch normally. [manual; merge queue order by the supervisor]
- One-at-a-time merges open no batch: the merge queue stays paused for the whole serial list; per PR, after its land merge, the supervisor runs the required gate on its head, merges it with `gh pr merge <n> --merge --match-head-commit <head>`, and does the close-out (board status, queue `[done]`, retarget stacked PRs before the branch is deleted). Lifting a pause does not set the order: the queue batches whatever is eligible first. [manual]
- Never push to a PR that is a member of a running batch. [pre-push hook: fails open when the queue state is unreadable]
- A migration number already used on the default branch refuses the push. [pre-push hook]
- Open branches that take the same next migration number name the shared chain in each queue line; the later merger re-chains inside its land merge commit. [manual; the pre-push hook sees only numbers already on the default branch]
- A wave lands its members together at close. The close rule: every member run has ended, or a fixed time after the wave opened (default 4 h, plain configuration); runs still going at the deadline are left out and continue under the normal rules. [wave.py]
- `wave.py close` merges the base into each migration member and renumbers its migrations onto its chain parent, merges every member onto the base in one integration branch (migration members first, in chain order), regenerates generated files once and records the integration head; `--dry-run` shows the order, the renumbering plan and every conflict without writing anything. [wave.py]

## 7. Merge queue

- A ready PR without `hold`, with a usable review verdict on its head and no unresolved threads, enters the next batch by itself. [merge queue]
- Batch size and the related-test selection cap are project settings; a member that would exceed the cap waits for the next batch. [merge queue]
- A wave's PR with a recorded integration pass on its head batches alone; the related-test cap is waived only while the pass covers exactly that head. The batch gate still runs once. [merge queue, wave.py passed-heads]
- The batch gate runs the full suite on the batch head; a job that failed on a timeout is an environment failure and is rerun once. [merge queue]
- A merge happens only through the gate, with a review verdict on every member head. [require-remote-review, merge queue]
- Watch the queue log for the first gate failure and dispatch the fix at once; the failure test list is complete only after every job ends. [manual]
- Only people or the coordinating session set or remove `hold`; the queue never does. The coordinator removes a hold whose recorded reason has cleared without asking the Owner again; a hold the Owner set himself or a safety stop waits for the Owner. Clear a drop marker only with the queue's clear tool. [merge queue; owner-ask.py refuses hold-removal questions]
- Lifting a merge-queue pause does not resume a stopped batch. After an unpause, check whether the batch PR that caused it is still open and land it with `batch-resume.sh`. [manual; batch-resume.sh lands it]
- Merging inside standing authorization needs no new question once every applicable check and review is on the final head. [require-remote-review]

## 8. Cleanup

- Every branch ends: merged, folded into another branch, or closed with a recorded reason. [stale-work-watch.py: report]
- Delete a branch or worktree only when every commit is reachable from the default branch or its head equals a merged or closed PR head that is still fetchable (`git ls-remote origin refs/pull/<n>/head` returns that head), nothing is uncommitted and no Owner retention applies; re-check the head at deletion. [manual]
- Remove a worktree with `git worktree remove`, then `git worktree prune`; never delete its directory. [manual]
- Record every deletion of a branch, worktree or file set in the PR description or a record. [manual]
- Branch owner for stop-guard refusals: the owner of an unpushed branch is, in order, its Codex run's owner (the run's `CLAIMED` file, then its run-meta owner), then the `owner=` field of the queue line naming the branch or its open PR, then that line's newest note, then the routing rules. A queue line for a PR's branch therefore carries `owner=<lane>`; without one, a refusal for the unpushed branch (a land merge, for example) falls to routing. [work-owed-guard.py `owner_of`, work_sources/gh_queue.py]
- Before reporting, run `stray-procs.sh <own worktree>` and name what it lists; only the coordinator kills, with scoped evidence. [stray-procs.sh: refuses unsafe kill scopes]
- Close issues verified as delivered on the default branch; leave a partly delivered umbrella issue open with its remaining work. [manual]
- Stop-guard exemptions: the unpushed-branch check (`stale-work-watch.py unpushed_branches`) honours only a `[later]` queue line whose newest note names the branch and cites a current ruling; a deferred retention record (`retained_branches`) covers only the leftover check. A reference-only local branch needs both. The guard reads a report up to 40 minutes old, so after answering a queue wait or retiring or acking a run, refresh it with `stale-work-watch.py --report`; a coordinator answer is the newest note (notes are separated by " | ") and starts with "(coordinator)". [stale-work-watch.py, dispatch-stop-guard]
- Closing or superseding a PR leaves every queue line that waits on it without a trigger: in the same turn repoint those lines to the replacement (`[wait <new>]`, `owner=`) and name their kept branches, or the watcher reports them as unrouted leftovers. [stale-work-watch.py: report]

## 9. Records

- Rulings, acceptance results, copy, deferred findings, memory and task specs live only in the records store, written through `records.py` with `RECORDS_ACTOR` set; generated Markdown is read-only. [records.py]
- Reports, briefs, plans and notes never go into a file; agents report in their final message, persistent text goes to `records.py` on stdin. [block-record-files]
- A queue line changes at every state change of its package; `{pr=new}` becomes `{pr=#N}` when the PR opens. [collect-to-pr.py --queue; manual otherwise]
- Progress goes to the owning issue at delivery checkpoints, not as a PR per update. [manual]
- A handoff at context exhaustion or a budget stop is a task record with live PR, branch and run state. [manual]
- Standing rules live in records, are cited from CLAUDE.md or this file and are enforced by a tool or hook; memory holds no copy. [manual]
- Every status statement (PR state, counts, estimates) comes from a command run in the same turn; a claim about a cause cites a source checked in that turn, never a file name or a note. [manual]
- Task records are created only with `records.py task-add --id <id> --body-file -` and changed with `task-update --replace OLD NEW` or `--body-file -`; there is no `--append`, and `add task` is refused. [records.py]

## Project overlay

Each project's CLAUDE.md (and AGENTS.md for Codex) defines, in one short section:
- build nodes, slot counts, and whether tests may run on the coordinator host;
- the routing table: agents, Codex models and efforts per risk class;
- the queue record and its line format, the pre-dispatch hook, lane names and the role marker;
- review: the remote reviewer and its head marker, review tiers or labels, the in-place finding policy;
- merge queue: batch cap, related-test cap, gate, pause and resume;
- pre-commit and pre-push hooks and their pass markers;
- generated files excluded from the conflict matrix and regenerated at land;
- PR and issue text language.
