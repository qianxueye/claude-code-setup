---
name: local-agents-run
description: Dispatch a fix or read-only triage task to Codex running on this Mac (project-a or project-b) through ~/.claude/tools/local-agents-run.py, then review and commit its uncommitted diff. Use when the user says 本地codex, 本机codex, local codex or 派给本地codex, or names a model (gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra, gpt-6-luna; the older gpt-6.1-sol and gpt-6-astra map to them) together with 本地/本机/local. Not for remote Codex on a review server or the remote reviewer, which use the same model ids.
---

# Local Codex dispatch

Tool: `/usr/bin/python3 ~/.claude/tools/local-agents-run.py <new|inputs|run|report|commit> <task> --repo webapp|mobile`; each subcommand has `--help`. Its output is compact: read `report` (status, claimed files, check counts, proposed commit subjects, the not-done lines and User-decision mentions), not `events.jsonl` or a full worktree dump. Open `last-message.md` only where `report` truncates.

Every Codex CLI run, any project or host, goes through `codex-stall-watch.py`; there is no total time limit.

## When
- The User asks for local Codex, or names a model together with 本地/local.
- The work has a written contract: defects with file:line and a named test value, a read-only inventory, or a console/app segment against a written API contract.

## Model routing
- project-a, by complexity and never by the area a task touches: `gpt-6.2-sol medium` for docs and mechanical edits, `gpt-6.2-sol high` for specified work with explicit steps, `gpt-6.2-astra high` only when the executor must design or judge (ambiguous requirements, cross-module invariants, concurrency), xhigh only when needed.
- mobile session: `gpt-6.2-sol high` for console/app segments against a written API contract; authorization and state-machine segments go to Fable, not Codex.
- Only `gpt-6.2-sol` and `gpt-6.2-astra` are used; `gpt-6.1-terra`, `gpt-6-luna` and older ids are not. Pass `--model` on every `run`.

## Flow
1. `inputs <task> --issue N… --pr-files N…`: Codex cannot reach GitHub, so issues and in-flight PR file lists go to `codex-local/<task>-inputs/`.
2. `new <task> [--kind fix|triage]`, then fill every `<<FILL…>>`; `run` refuses while one remains.
3. `run <task> --base <ref> --branch <br> [--model M] [--effort E] [--web|--android] [--stall-sec N]` with Bash `run_in_background: true`. Use `--dry-run` first when unsure. The completion notice carries the `local codex <task> exit=` line. Runs have no total time limit; a run is stopped (exit 124, state "stalled") only when its events log and its process group CPU time have not changed for `--stall-sec` seconds (default 1800).
   - In a wave, add `--wave <id> [--item <queue id>]`: `--base` must resolve to the wave's base (`wave.py status`), and the started run is recorded as a member.
4. `report <task>`: exit, BLOCKED or launcher failure, status and diffstat, moved refs, claimed vs actual files, check counts, proposed commits, not-done lines, tokens.
5. Review the diff yourself: `git -C <wt> diff HEAD`, then read every `??` file `report` lists (new tests are untracked, and look-ahead hides there). Codex follows the task literally; check read-then-write races, dedup and identity keys, the symmetric case, and look-ahead that its own test may assert. Do not call the result clean before this review.
   `auto-collect --repo <key> [--apply]` retires runs whose work is already in a pushed PR or the main branch; a dry run prints one line per run.
6. `commit <task> -m <subject> [-m <body>] --trailer "<line>"…`: stages only changed files, skips launcher links, signs, never pushes. Use `--only`/`--exclude` to follow Codex's proposed commit split. It refuses when the index holds staged paths outside the pick, and when the worktree is only guessed from its name (pass `--wt`).
7. Push, PR, labels and review gates stay with the main session.

## Slots
At most 2 local runs at once. Under a lock held until the launcher starts, `run` counts `codex exec` processes and launchers still in setup; it refuses a third unless `--force`, and refuses a worktree where a run is active.

## Node hosts
Work that needs a toolchain this Mac lacks (demo Swift, xcodebuild for a simulator destination, cargo, go) runs on a build node from `~/.claude/tools/local-agents-run.hosts.json` (adding a host is a config-only change).
- `run <task> --repo R --host <name> --base <ref> --branch <br> [--sibling <dir>@<sha>]… [--no-wait]`: same validation and prompt as a local run, plus a node paragraph in the preamble. The base and each sibling (a repo under the GitHub root, e.g. `demo-core`, `demo-readers` for `demo-macos`) go to the node as git bundles and are cloned side by side under `<work root>/<task>/src/`; the base is checked out on `--branch`. Siblings are read-only reference: only the base repo's changes come back.
- `--wait` is the default: `run` blocks and prints the `local codex <task> exit=` line like a local run, so use Bash `run_in_background: true`. `--no-wait` returns once the node run has started; `status` and `report` follow it.
- `--web` on a node installs the webui dependencies only; no browser runs during a Codex run. Browser checks run after collection: `node-check.py e2e --worktree <wt> [-c <config>] [--grep <pattern>]`.
- Slots are per host (`max_runs`, default 2): tool runs plus any other `codex exec` on the node; `--force` overrides.
- `report` fetches events, last message and stderr, takes `git add -N . && git diff --binary <base>` from the node checkout, and applies it with `git apply` to the local worktree (`--wt`, default derived from `--branch`; created at base when missing). It refuses a worktree that is dirty or not at the base commit and keeps the patch as `node.patch`; a second `report` does not apply it again. `commit` then works unchanged. While the node run is still running, `report` applies nothing.
- `status` adds the node runs (with `host`, `host_fresh`) and a top-level `hosts` list: state `ok|stale|unreachable|unknown` and the `codex exec` processes on the node that this tool did not start. It reads a cache under `~/.cache/codex-local-status` and starts a detached `hosts-refresh` (3 s ssh connect timeout) when the cache is older than 60 s; it never waits for ssh.
- Never touch `~/actions-runner` or `~/demo-tests` on a node. The node stall watchdog is mandatory; the generated launcher uses it.

## Rules kept elsewhere
- Codex's operating rules and final-message format: `codex-local/preamble.txt` of each repo; the launcher prepends it. Task files do not repeat it.
- Records store (rulings, acceptance, copy): the project-a preamble already sends Codex to `records.py`; cite record ids in the task.
- PR, review, copy and commit rules: CLAUDE.md.

## Keeping dispatched work moving
- Before ending a turn, collect every finished run and node test, or arm a Monitor that wakes you when it finishes; a finished run left uncollected is backlog.
- Local work unpushed for over an hour gets an owner and a next step before any new dispatch.
- A branch that merged main or re-recorded pins twice without landing does not merge main again: land it next, or fold it into the tree it conflicts with.
- Hash pins are re-recorded once at the land step; Codex never recomputes them (the fix template says so).
- A session that dispatches arms a recurring board check (CronCreate, every 20 minutes): drain backlog first, then fill free slots from the queue, until the queue is empty.

## Traps
- `exit=0` can mean blocked (symlinked writable root); `report` prints BLOCKED from `stderr.log`.
- webapp PostgreSQL port = 55400 + cksum(task) % 400. `run` refuses a port it cannot bind; `report` prints the `pg.log` FATAL when the launcher failed. Rename the task and pass `--wt` to reuse the worktree.
- `$HOME/briefs` is a symlink; task files name real paths, which `new` prints.
- The volume name has U+2018 (‘), not U+2019 (’); copy paths from tool output.
- Codex cannot commit in its sandbox; changes stay uncommitted until `commit`.
- The main `.git` is writable to Codex; `report` diffs local heads against `refs-before.txt` and flags reflog entries by `codex (`.
- A task dir that already holds `events.jsonl` is not reused; name follow-ups `<task>-fix1`.
- Two mobile runs at once: create both worktrees first, because each launcher runs `git worktree add`.
- `stderr.log` holding only "Reading additional input from stdin..." is benign.
- `codex-board.py` is gone; local runs get no board card.
- Do not edit `local-impl.sh` or `mobile-impl.sh` while a run uses them.
