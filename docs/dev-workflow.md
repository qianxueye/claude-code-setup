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
- Lane: a registered session with one role: coordinator, supervisor or package owner.
- Wave: the packages of one triage, started from one recorded base commit, integrated and verified together, published as one PR and merged as one batch.

## 1. Dispatch

- Sections 1, 6 and 7 live in skill `dev-workflow-ops`; load it before dispatching a run, subagent or session. [skill]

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
- An Owner approval or answer decides every later case of the same type, whose handling follows the same logic, without asking again, in any session: the acting session reads the stored ruling that holds the Owner's verbatim quote, cites its id, and never acts on a relayed claim alone. A case whose conditions differ (scope, irreversibility, money, a new kind of action) still goes to the Owner. A session never edits its own permission settings. [manual]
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

- Outside a wave, a local commit goes into a PR in the same turn: folded into its open PR or the area's bundle PR, or opened as a new PR (a draft when unfinished), within the PR budget below. [collect-to-pr.py]
- PR budget (rul-directive-2026-12-13-no-excess-prs): a new work PR is refused once the rolling window holds the budget of work PRs, or when its diff is under the minimum size (values in collect-to-pr.json `pr_budget`, plain configuration); a refused branch is held with a `[later]` queue line and joins a wave or a same-type bundle branch. Wave PRs only count; main-red, p0 and migration-step pass with `--budget-exception`. [collect-to-pr.py]
- An unpushed committed branch is owed by its owner after 15 min (default, plain configuration) and refuses that session's stop. A wave member is owed only from its wave's close (or close deadline) plus a grace period (default 4 h, plain configuration); unreadable wave state falls back to the 15-minute rule. [dispatch-stop-guard, stale-work-watch.py: report]
- A wave publishes its integration head as one PR when it closes; member branches are never pushed as PRs of their own. `collect-to-pr.py --wave <id> [--spec <json>]` pushes that one PR. The PR gets one review and one fix round. [collect-to-pr.py, wave.py]
- Review first where a repository's collect-to-pr config sets `review_first` (rul-directive-2026-12-15-review-before-tests-10-min-cap): a push needs only the static checks on the exact commit (mypy --strict; collect-to-pr writes `static-ok`), no test runs before the head's clean review verdict, the merge queue's member precheck and batch gate run the tests, and node-check withdraws a test run past `max_test_seconds` (600 s, plain configuration). Elsewhere a targeted-test pass on the exact commit is enough to push. Only a branch the PR budget refuses waits for a bundle. [pre-push hook, collect-to-pr.py, node-check.py]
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

- In skill `dev-workflow-ops`; load it before a land step (base merge, pin re-record, migration re-chain). [skill]

## 7. Merge queue

- In skill `dev-workflow-ops`; load it before any merge-queue action (hold, drop marker, pause, batch). [skill]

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
