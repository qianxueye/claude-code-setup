---
name: github-project-board
description: Run a GitHub Projects (v2) board as a status machine driven by evidence — what each Status role means, which statuses only a human sets, the one script that writes the rest, triage of new issues, built-in workflow policy, the read-only doctor report and the acceptance column. Load before changing a board's statuses, fields, options or built-in workflows, before editing board-sync.py or its config, when a card sits in the wrong column, and when setting up a board for a new project.
---

# GitHub project board

Status of an issue or PR card is derived from evidence on every run; a person sets only the human-only statuses.
Enforcers in brackets: `[board-sync]` is `~/.claude/tools/board-sync.py`, `[doctor]` is its `doctor` subcommand, `[manual]` means nothing enforces it yet.

## Status roles

Config `statuses` maps ten roles to the board's option names. The script reasons in roles, never in option ids.

| Role | Set by | Enters when | Leaves when | Evidence |
|---|---|---|---|---|
| backlog | human only | a person parks it | a person moves it; closing → done | none; nothing writes it |
| ruling | script at triage or from an owner mark; then human only | unlabelled new issue; queue mark `owner` | the decision is recorded and a person moves it; closing → done | decisions-ledger line (orphans reported) |
| blocked | script | queue mark `wait` with an undelivered target | every wait target delivered → ready | queue record, delivery snapshot |
| ready | script | queue mark `next`; triage ready label; work item with no live run; PR checks failed, findings open, draft or dropped from a batch | a run starts, a PR opens, a wait appears | queue record, dispatch registry, merge-queue verdict |
| in_progress | script (also a dispatch hook on its own draft cards) | queue mark `run`; a live dispatch within the window; draft PR | the run ends with no PR → ready; a ready PR → review | dispatch registry, PR draft state |
| review | script | merge-queue verdict says a review is running or pending; without a merge-queue source, any open ready PR; an issue's open ready PR with no other evidence | review clean → merge; findings → ready | merge-queue verdict, open PR refs |
| merge | script | merge-queue candidate, batch member, paused queue or CI still running | merged → acceptance or done; dropped → ready | merge-queue verdict, batch PR body |
| acceptance | script | last linked merged PR is complete; all queue lines `done`/`later`; PR label `acceptance` | a person closes the issue → done; a new queue mark → work | merged PR title and body, queue record |
| deferred | human only (script only at triage from a deferral label) | the Owner approved "not now" | a person moves it back | Owner ruling |
| done | script on close or merge; human | issue closed, PR merged; triage done label | a person moves it; the script never moves an open card out of done | issue or PR state |

- An issue with open linked PRs takes the least advanced of their stages (work < review < merge < acceptance). [board-sync]
- An active queue mark outranks inferred evidence, but it never moves a human-only card and never overrides a merge-queue verdict of review or merge. [board-sync]

## One write path

- Status of issue and PR cards is written only by board-sync. A person writes the human-only roles in the web UI; built-in workflows write only on close, merge and reopen. Other tools write only their own fields or their own draft cards. [board-sync; manual for other tools]
- Config holds names, never ids: project, field and option ids are resolved by name on every run, because GitHub issues new option ids when an option is replaced. A missing project or Status field stops the run. [board-sync resolve]
- A status the board lacks is listed as unwritten ("看板缺少选项"), including a newly added card left without a Status; the script never creates Status options. [board-sync set_status]
- A real run creates the text field named in `fields.own` when the board lacks it; `--dry-run` only reports it as missing. [board-sync own_field]
- After a manual move or a config change, run `board-sync.py --dry-run` and confirm the next sync does not flip it. `--dry-run` writes nothing to the board but still rewrites the two `state_files`. [manual]
- Editing the live script: write a temp file and `os.replace` it, keep a `.bak-<date>-<tag>` copy, and prove `--dry-run`, `--only` and `--issue-candidates` output identical old → new → old. [manual]

## Human-only statuses

- The sync never moves a card out of backlog, ruling, deferred or done. Closing moves it to done, except while an active queue mark names it; then the mismatch is printed. [board-sync HUMAN_SET]
- Deferred is never derived. The script writes it only at triage from a deferral label, and that label needs the Owner's approval of the deferral. A blanket "other defaults" answer does not cover moves to deferred or backlog. [board-sync new_issue_status; manual]
- Backlog is never a default parking place. [board-sync]

## Triage

- Each run adds every open issue that is not on the board: done labels → done; deferral labels → deferred; ready labels → ready; otherwise ruling. An issue a queue line names takes its queue stage instead. [board-sync]
- Each run adds open PRs at their stage (draft → in_progress, else review), removes merge-queue batch PRs and archives merged PR cards outside the work columns. [board-sync]
- Label an issue in the call that creates it; fill the ruling-question field for a ruling card. A moved card is not a disposition: the issue gets a comment that closes it with evidence, names the remaining work or asks the Owner. [manual]
- Every ruling card has an open or later line in the decisions ledger; cards without one are listed when `sources.decisions_ledger` is configured. [board-sync ruling orphans; stale-work-watch relays]
- Every open issue in ready, blocked or in_progress has a queue line; cards without one are listed. [board-sync board orphans]

## Built-in workflows

- Policy lives in config `workflows` (name → on or off); doctor reports differences. Change them only in the web UI; the API exposes only name and enabled state. [doctor: report]
- Keep on: Item closed, Pull request merged, Item reopened, Auto-archive items, Auto-add sub-issues.
- Keep off: Item added to project, Pull request linked to issue, Auto-close issue.
- The value Item closed, Pull request merged and Item reopened set is configured in the UI and not readable through the API: unverified. [manual]

## Drift report

- `board-sync.py doctor [--json] [--archived]` reads only. It reports built-in workflows against policy, Status options missing from or extra to the config, item counts per single-select option (archived items only with `--archived`, which is slow), the moves the next sync would make, and evidence the sync leaves alone: a queue mark against a human-only card, a `run` mark with no live dispatch, an open issue in done without a done label. With a queue source it also lists cards without a queue line, and with a decisions-ledger source ruling cards without a ledger line. It never moves or reopens a card. [doctor]
- Run it before changing fields, options or workflows, and after manual moves. [manual]
- Retiring an option or field is the Owner's choice: one ledger line with the doctor counts, the options and a default of no change. [manual]

## Acceptance column

- An issue leaves review or merge for acceptance when its last linked merged PR is complete; a PR whose title says partial, or whose body line for the issue says partial delivery, sends it to ready. [board-sync stage_without_open_pr]
- On such a move the script writes `<auto prefix>关联 PR #N 已合并，交付是否完整待核对` to the note field, unless a person wrote a note there; it never overwrites a manual note. [board-sync write_note]
- Acceptance is recorded against the candidate actually running; then the issue is closed with evidence and goes to done. A partly delivered umbrella issue stays open with its remaining work. [manual]

## Config

`board-sync.json` beside the script, or `--config PATH`, or `BOARD_SYNC_CONFIG`. Keys: `repo`, `project` (`owner`, `owner_type`, `number`), `fields` (`status`, `note`, `own`), `statuses`, `human_only`, `triage` (`done_labels`, `deferred_labels`, `ready_labels`), `workflows`, `sources` (each optional: `github_request`/`github_state` else the gh CLI, `queue_record`, `merge_queue_dir`, `dispatch_registry`, `dispatch_hook`, `records_tool`, `decisions_ledger`; `queue_record` needs the queue adapter modules `train_followups` and `atc-reconcile`, which claude-code-setup does not include), `state_files` (`ruling_orphans`, `board_orphans`). Every value is plain configuration. Template: `config/board-sync.example.json` in claude-code-setup.

## Project overlay

Each project appends one section to its local copy of this skill: the board and config path, how the sync is scheduled, role-to-option names, evidence sources, the rulings behind the roles, triage labels, and a field contract table (field, type, written by, contract) that names every other tool writing to the board.
