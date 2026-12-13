---
name: dev-workflow-ops
description: Development workflow sections 1 (dispatch), 6 (land) and 7 (merge queue). Load before dispatching any executor run, subagent or session, before a land step (base merge, pin re-record, migration re-chain), and before any merge-queue action (hold, drop marker, pause, batch, gate failure).
---

# Development workflow: dispatch, land, merge queue

Sections 1, 6 and 7 of `docs/dev-workflow.md` (installed at `~/.claude/docs/dev-workflow.md`), loaded on demand; the terms, precedence and enforcer tags of that file apply here.

## 1. Dispatch

- Verify live issue, PR and branch state before writing a brief; stop if the item is already delivered. [manual]
- Look for a branch or worktree already carrying the item (`git branch --list`, `git worktree list`, open PRs); it folds into that PR, never a new run. [manual]
- Open a wave with one triage: `wave.py open` takes the named items (`--item`, `--pr`) and the opening lane's own ready items (`--lane`, the lane named in an item's newest note), records the base commit, the members that already have a PR and the close deadline; each new run joins with `local-agents-run.py run --wave <id>` and starts at that base. A wave takes packages of one type, so its PR holds one type. [wave.py, local-agents-run.py]
- Before a parallel wave, run `conflict-matrix.py --repo <clone> --open-prs --local-ahead --fetch`, generated files excluded. [conflict-matrix.py: report]
- Packages with a real conflict (overlapping hunks or a shared migration chain) share one worktree and one PR; overlap without a conflict runs in parallel. [conflict-matrix.py: report]
- Work that depends on an unmerged PR stacks on that PR's pushed head instead of waiting; the stacked PR names its base, merge order and acceptance. [manual]
- Fill every free executor slot from ready board items on each tick, unasked; skip only items that change the same functions as in-flight work. [dispatch-stop-guard]
- Waiting or looping work gets an owner in parallel; it never holds back new dispatch. [stale-work-watch.py: report]
- The supervisor arms the recurring board tick at its start (default every 20 min, plain configuration; `lane-start.py supervisor` prints it) and runs until the board is empty. [lane-start.py]
- Standing sessions: the coordinator, which decides and reports, and the supervisor below; there are no standing stage or area lanes. Executors still fill every free slot. An rdispatch run belongs to the session that launched it (`rdispatch.py run` takes no owner); to have the supervisor collect it, hand it over after launch with `local-agents-run.py handoff <task>-a<n> --repo <repo> --to supervisor --reason <text>` (the attempt run name that the receipt's `next:` line prints). A finished run is collected by a short-lived typed subagent, which reads the run's record, compares the diff with the Fix scope, commits, publishes and retires the run, then ends. A package that needs several review rounds may get one owner session started from `lane-start.py package`; it ends when its PR merges or is handed back and never stays registered waiting for messages. Results go into records; a message carries a record id and one line. [manual; lane-register.py --check lists unregistered roles]
- A new session opens only for a package owner, a coordinator or supervisor replacement (account switch, or context within 10% of exhaustion, plain configuration), or work the Owner asks to run separately. Free executor slots add runs and subagents, never sessions. [manual]
- Collection and checks run through typed subagents with no fixed cap: machine load limits how many open at once. Open one per ended run, for independent read-only checks (copy review, diff against the Fix scope), and for investigations whose result the session needs in the same turn. A collecting subagent commits and publishes only its own run's branch and reports to the session that opened it; no subagent writes a worktree another writer holds. [manual]
- Supervisor lane: one Sonnet session at medium effort, marked `<marker>: supervisor`, owns the merge-queue and stale-work-watch monitors; collects, retires and routes ended runs; triages a batch gate failure (names the culprit with evidence, marks it draft, lifts the pause); routes free slots and launches rdispatch runs; and writes the verdict marker for a head whose only findings are P2/P3 with 0 unresolved threads. It takes the routine wakes: queue items whose next step is collect, push, land or wait carry `owner=supervisor`, written by the dispatcher at dispatch, so the stop guard refuses the supervisor while they are overdue; `dispatch`, `run` and `leftover` items reach it through the existing `routing` config. It wakes the coordinator only for design seat results, redesign and gate-only records, Owner questions and rulings, and cross-package conflicts, by one message carrying a record id; design choices, holds and drop markers also go to the coordinator. Held PRs the coordinator owns stay with the coordinator. [work-owed-guard routing, role-autoregister]
- The work-owed stop guard does not refuse a stop over a stale-PR item whose run is verifiably live: exact repository and task or branch identity, a live pid whose start time matches the run record; any unreadable input refuses as before (README "欠账 Stop 守卫"). [work-owed-guard]
- Session effort follows the complexity of the work, never its area: the strong model at high for the coordinator and for a package owner that must design or decide (ambiguous requirements, cross-module invariants, concurrency, a redesign without a settled record), at medium for a package owner that applies a settled record or fixes bounded findings, whatever area it touches; Sonnet at medium for the supervisor; xhigh or max only for a single bounded design seat the coordinator names. [manual]
- Standard lane start-up: one plain-configuration file (`lanes.json`) defines per role the model and effort, duties and escalations, the exact monitors to arm and re-arm, the start-up hooks and tools, and its rulings; `lane-start.py <role>` prints the standard brief, the roles are coordinator, supervisor and package; the coordinator starts or replaces a session only from it, and the role marker injects that role's checklist at registration. [lane-start.py, role-autoregister]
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

## 6. Land

- The land step is the last change on a branch: merge the base once, re-record each hash pin once, run targeted tests on files changed on either side and their importers, push. [main-merge-guard, pre-push hook]
- A branch that merged the base or re-recorded pins twice without landing lands next or folds into the tree it conflicts with; it never merges the base again. [main-merge-guard, stale-work-watch.py: report]
- A branch stacked on a PR that merged through the queue needs no base merge. [manual]
- A red batch gate is answered at its cause, never by another base merge into the members: [main-merge-guard; manual otherwise]
  - a member merges the base again only when its own diff conflicts with the base or its fix needs code that exists only on the base, and its queue line names which;
  - pure generated views (code maps, doc indexes and other generated checks) belong to the merge queue, which regenerates them on the batch tree and the member precheck tree; a member never merges or pushes only to refresh them;
  - a ratchet budget (code size, prose) over its baseline is cut in the member that grew it, on its current head; when the default branch alone is over, one PR from the default branch fixes it and the members re-batch unchanged;
  - a red default branch is fixed by one PR; the members stay unchanged and ready;
  - a member is drafted only with evidence in its own changed files; an unattributed failure goes to the coordinator;
  - a PR past the review-round cap gets no base merge; it is rebuilt from the default branch (workflow §5).
- Prove a hand-resolved conflict keeps both sides (`git show :2:<path>` and `:3:<path>`) and their order, and add importers of hand-resolved files to the land test set. Order: when one side adds a completeness or validity rule for a read (for example unread symbols) and the other side adds a state write from that read, the write runs only after the rule has passed. [manual]
- PRs whose land touches shared counters or generated files (version labels, a version registry, migration numbers, hash manifests, generated indexes) land one at a time in the coordinator's fixed order, so each one's single base merge already contains the previous one; PRs that touch none of them batch normally. [manual; merge queue order by the supervisor]
- One-at-a-time merges open no batch: the merge queue stays paused for the whole serial list; per PR, after its land merge, the supervisor runs the required gate on its head, merges it with `gh pr merge <n> --merge --match-head-commit <head>`, and does the close-out (board status, queue `[done]`, retarget stacked PRs before the branch is deleted). Lifting a pause does not set the order: the queue batches whatever is eligible first. [manual]
- Never push to a PR that is a member of a running batch. [pre-push hook: fails open when the queue state is unreadable]
- A migration number already used on the default branch refuses the push. [pre-push hook]
- Open branches that take the same next migration number name the shared chain in each queue line; the later merger re-chains inside its land merge commit. [manual; the pre-push hook sees only numbers already on the default branch]
- A new required check never holds in-flight PRs. It first lands report-only: its script and baseline are on the default branch, but it is not in the preflight's required list, which CI and member precheck run. Its own report over the default branch merged with each open PR head (conflicting heads on their own tree) gives the grandfather set: per entry, the base value plus every open PR's own growth, shared history counted once. That set lands in the baseline; the switch PR then only adds the check to the required list, after a rerun over the open heads shows nothing above the baseline. A non-required workflow is not report-only, because its failure on a batch PR stops the batch. [manual]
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
